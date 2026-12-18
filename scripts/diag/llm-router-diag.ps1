# llm-router work-computer diagnostic for native Windows (PowerShell 5.1 and 7).
#
# Run it from a PowerShell window (not from cmd.exe):
#
#   powershell -NoProfile -File .\llm-router-diag.ps1 | Out-File -Encoding utf8 llm-router-diag.txt
#
# Use exactly this form. `> llm-router-diag.txt` writes UTF-16 on Windows PowerShell 5.1;
# `| Out-File -Encoding utf8` writes UTF-8 on both Windows PowerShell 5.1 and PowerShell 7.
# The script itself writes nothing: the file is made by your Out-File, not by the script.
# Then send llm-router-diag.txt AS A FILE (attach it). Do not paste it into a chat: one chat
# message is cut at 4096 characters and the report is longer than that.
#
# If the execution policy blocks the file, this runs its text as a script block. It changes no policy:
#   powershell -NoProfile -Command "& ([scriptblock]::Create((Get-Content -Raw .\llm-router-diag.ps1)))" | Out-File -Encoding utf8 llm-router-diag.txt
#
# READ-ONLY: creates, changes and deletes nothing; starts/stops no service or task; installs nothing;
# does not need admin; does not touch the execution policy.
# NO NETWORK: launches only local --version commands (python, pip, pipx, uv, claude, llm-router),
# `ollama list` (only when an Ollama server process is already running, because that command starts
# the Ollama app otherwise), and one more router command that was read and found non-mutating
# (`llm-router install --check`). `codex` and `gemini` are never executed (`codex --version` writes
# under ~/.codex); their version is read from package metadata.
# Every external command has a hard time limit, its captured output is capped at 64 KB, and its whole
# process tree is ended at the limit. Every printed line goes through one redaction function that
# FAILS CLOSED: a line that cannot be redacted is dropped, never printed raw. The redaction is
# self-tested before anything is collected; when the self-test fails, or the PowerShell language mode
# is not FullLanguage, the script stops with one clear line.
# Values of environment variables are never printed, except a short allowlist of non-secret mode flags.

$ErrorActionPreference = 'SilentlyContinue'
$LrdVersion = '1.1.0 2026-12-18'
$LrdFileHint = 'SEND THIS REPORT AS A FILE: save it as llm-router-diag.txt and attach the file. Do not paste it: a chat message is cut at 4096 characters.'
$LrdCap = 65536
# The redaction below needs .NET method calls. A restricted language mode (ConstrainedLanguage on a
# managed PC) blocks them, so the script must not go on: it could print lines that were not redacted.
$LrdLangMode = "$($ExecutionContext.SessionState.LanguageMode)"
if ($LrdLangMode -ne 'FullLanguage') {
  Write-Output "llm-router-diag: this PowerShell runs in language mode '$LrdLangMode', not FullLanguage. Refusing to run, because the output could not be redacted. Nothing was collected. Run llm-router-diag.sh from Git Bash or WSL instead."
  Write-Output '== END == lines=2 complete=NO (PowerShell language mode is not FullLanguage)'
  return
}
$AuditedRouterVersion = '16.7.0'
$script:Lines = New-Object System.Collections.Generic.List[string]
$script:Facts = @{}

$Allow = @('LLM_ROUTER_ENFORCE','LLM_ROUTER_WHOLE_TASK','LLM_ROUTER_CODEX_WHOLE_TASK','LLM_ROUTER_ZERO_CLAUDE',
  'LLM_ROUTER_ZERO_CLAUDE_SCOPE','LLM_ROUTER_CLAUDE_SUBSCRIPTION','LLM_ROUTER_GEMINI_SUBSCRIPTION',
  'LLM_ROUTER_SUBSCRIPTION_PROVIDER','LLM_ROUTER_LOCAL_TEXT_JOBS','LLM_ROUTER_LOCAL_AGENT','LLM_ROUTER_LOCAL_TIER',
  'LLM_ROUTER_LOCAL_MODEL','LLM_ROUTER_OLLAMA_MODEL','LLM_ROUTER_CLASSIFIER_MODEL','LLM_ROUTER_CLASSIFIER_BACKEND',
  'LLM_ROUTER_CLASSIFY_LOCAL_ONLY','LLM_ROUTER_LOCAL_CLASSIFIER','LLM_ROUTER_HOOK_BUDGET_S','LLM_ROUTER_HOOK_LLM_LAYER',
  'LLM_ROUTER_HOOK_DIET','LLM_ROUTER_HOOK_LATENCY','LLM_ROUTER_STATUSLINE','LLM_ROUTER_STATUS_MODE','LLM_ROUTER_STOP_HOOK',
  'LLM_ROUTER_NO_AUTO_INSTALL','LLM_ROUTER_POLICY','LLM_ROUTER_PRESET','LLM_ROUTER_ENGINE_MODE',
  'LLM_ROUTER_DISABLE_SUBPROCESS_BACKENDS','LLM_ROUTER_SUBAGENT_CLI_DELEGATION','LLM_ROUTER_AGENT_ROUTE_CODEX',
  'LLM_ROUTER_BASH_COMPRESS','LLM_ROUTER_RESPONSE_ROUTER','LLM_ROUTER_LOG_LEVEL','LLM_ROUTER_HTTP_TIMEOUT',
  'LLM_ROUTER_OLLAMA_TIMEOUT','LLM_ROUTER_MCP_DEADLINE_S','LLM_ROUTER_PROXY_PORT','LLM_ROUTER_GATEWAY_PORT',
  'LLM_ROUTER_SERVICE_PORT','LLM_ROUTER_SLIM','LLM_ROUTER_QA_ROUTING','LLM_ROUTER_DELEGATE','LLM_ROUTER_SESSION_KIND',
  'LLM_ROUTER_SCHEDULED','LLM_ROUTER_SEATS_AUTO','LLM_ROUTER_WEB_SEARCH','CLAUDE_CODE_USE_BEDROCK','CLAUDE_CODE_USE_VERTEX',
  'CLAUDE_CODE_USE_FOUNDRY','CLAUDE_CODE_ENTRYPOINT','CLAUDECODE','DISABLE_AUTOUPDATER',
  'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC','UV_NATIVE_TLS','NODE_TLS_REJECT_UNAUTHORIZED','PYTHONUTF8','PYTHONIOENCODING')
$Vocab = @('set','unset','yes','no','true','false','none','null','unknown','absent','present','configured','missing','ok','unreadable','empty','default','-','n/a','not')
$RouterNames = @('llm_router','llm-router','llm-routing','llm_routing')

# ---------------------------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------------------------
$UserHome = $env:USERPROFILE
$script:HomeLits = @()
if ($UserHome) { $script:HomeLits += $UserHome; $script:HomeLits += ($UserHome -replace '\\', '/') }
$script:UserLits = @()
foreach ($u in @($env:USERNAME, [System.Environment]::UserName, (Split-Path -Leaf "$UserHome"))) {
  if ($u -and $u.Length -ge 2 -and (@('user','admin','users','administrator','home','root') -notcontains $u.ToLower()) -and ($script:UserLits -notcontains $u)) { $script:UserLits += $u }
}
$script:HostLits = @()
foreach ($h in @($env:COMPUTERNAME, [System.Environment]::MachineName, $env:USERDOMAIN, $env:USERDNSDOMAIN)) {
  if ($h -and $h.Length -ge 2 -and ($h.ToLower() -ne 'localhost') -and ($h.ToLower() -ne 'workgroup') -and ($script:HostLits -notcontains $h)) { $script:HostLits += $h }
}
function Get-UrlHost([string]$u) {
  if (-not $u) { return '' }
  $m = [regex]::Match($u, '^(?:[A-Za-z][A-Za-z0-9+.-]*://)?(?:[^@/]*@)?(\[[^\]]*\]|[^:/?#]*)')
  if ($m.Success) { return $m.Groups[1].Value.Trim('[', ']') }
  return ''
}
function Get-UrlClass([string]$u) {
  if (-not $u) { return 'empty' }
  $h = (Get-UrlHost $u).ToLower()
  $port = 'default'
  $m = [regex]::Match($u, '^(?:[A-Za-z][A-Za-z0-9+.-]*://)?(?:[^@/]*@)?(?:\[[^\]]*\]|[^:/?#]*):(\d+)')
  if ($m.Success) { $port = $m.Groups[1].Value }
  if (@('localhost','127.0.0.1','::1','0.0.0.0') -contains $h) { return "localhost:$port" }
  if (@('api.anthropic.com','api.openai.com') -contains $h) { return $h }
  return '[CUSTOM-HOST]'
}
$script:NetHosts = @()
foreach ($n in @('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','ANTHROPIC_BASE_URL','ANTHROPIC_BEDROCK_BASE_URL','ANTHROPIC_VERTEX_BASE_URL','OPENAI_BASE_URL','OPENAI_API_BASE','OLLAMA_HOST','OLLAMA_BASE_URL','PIP_INDEX_URL','PIP_EXTRA_INDEX_URL','UV_INDEX_URL','UV_DEFAULT_INDEX','NPM_CONFIG_REGISTRY')) {
  $v = [System.Environment]::GetEnvironmentVariable($n)
  if ($v) {
    $h = Get-UrlHost $v
    if ($h -and (@('localhost','127.0.0.1','::1','0.0.0.0','api.anthropic.com','api.openai.com','pypi.org','registry.npmjs.org') -notcontains $h.ToLower()) -and ($script:NetHosts -notcontains $h)) { $script:NetHosts += $h }
  }
}
# key: value / key=value. A quoted value runs to its closing quote.
$KvEval = [System.Text.RegularExpressions.MatchEvaluator] {
  param($m)
  $val = $m.Groups['v'].Value
  if (($val -eq '') -or ($Vocab -contains $val.ToLower()) -or ($val -match '^\d{1,8}$') -or $val.StartsWith('[') -or $val.StartsWith('<')) { return $m.Value }
  return ($m.Groups['k'].Value + $m.Groups['q'].Value + '[REDACTED]' + $m.Groups['c'].Value)
}
# scheme://host -> scheme://[NET-HOST] unless the host is this machine or a well-known public one.
$PubHosts = @('localhost','127.0.0.1','[::1]','0.0.0.0','[net-host]','[redacted]','api.anthropic.com','api.openai.com','pypi.org','files.pythonhosted.org','registry.npmjs.org','github.com','claude.ai','docs.anthropic.com','ollama.com')
$UrlEval = [System.Text.RegularExpressions.MatchEvaluator] {
  param($m)
  if ($PubHosts -contains $m.Groups['h'].Value.ToLower()) { return $m.Value }
  return ($m.Groups['p'].Value + '[NET-HOST]')
}
# Protect-LineCore does the work with errors made terminating. Protect-Line wraps it and FAILS CLOSED:
# if any step throws, the line is dropped and a fixed marker is printed instead. A line is never
# printed raw. ($Probe forces an error; the start-up self-test uses it to prove the wrapper works.)
function Protect-LineCore([string]$s, [bool]$Probe) {
  $ErrorActionPreference = 'Stop'
  if ($null -eq $s) { return '' }
  $s = [regex]::Replace($s, '\x1b\[[0-9;?]*[A-Za-z]', '')
  if ($Probe) { $s = [regex]::Replace($s, '(', '') }
  $s = [regex]::Replace($s, '://[^/@\s"]+@', '://[REDACTED]@')
  foreach ($h in $script:HomeLits) { if ($h) { $s = [regex]::Replace($s, [regex]::Escape($h) + '(?![A-Za-z0-9_.-])', '~', 'IgnoreCase') } }
  foreach ($h in $script:NetHosts) { $s = [regex]::Replace($s, '(?i)(?<![A-Za-z0-9_])' + [regex]::Escape($h) + '(?![A-Za-z0-9_])', '[NET-HOST]') }
  $s = [regex]::Replace($s, '(?i)(?<p>[a-z][a-z0-9+.-]*://(?:\[REDACTED\]@)?)(?<h>\[[0-9a-f:.]+\]|[^/:?#\s"<>),;]+)', $UrlEval)
  # Any user: the path segment after \Users\, /Users/, /home/ -> [USER] (Public, Shared, Default stay).
  $s = [regex]::Replace($s, '(?i)(?<=[\\/](?:Users|home)[\\/])(?!(?:Public|Shared|Default|\[USER\])(?:[\\/]|$))(?:[^\\/\s"<>|]+(?: [^\\/\s"<>|]+){0,2}(?=[\\/])|[^\\/\s"<>|:;,)]+)', '[USER]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{10,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])xox[abeprs]-[A-Za-z0-9-]{14,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{30,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])A[KS]IA[0-9A-Z]{16,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])ya29\.[A-Za-z0-9_-]{20,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])gsk_[A-Za-z0-9]{20,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9])pplx-[A-Za-z0-9]{20,}', '[REDACTED]')
  $s = [regex]::Replace($s, 'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}', '[REDACTED]')
  $s = [regex]::Replace($s, '[Bb]earer +[A-Za-z0-9._~+/=-]{8,}', 'Bearer [REDACTED]')
  $s = [regex]::Replace($s, '[Bb][Aa][Ss][Ii][Cc] +(?=[A-Za-z0-9+/=._~-]{8,})(?=[A-Za-z0-9+/=._~-]*[0-9=+/]|[A-Za-z0-9+/=._~-]+[A-Z])[A-Za-z0-9+/=._~-]+', 'Basic [REDACTED]')
  $s = [regex]::Replace($s, '(?i)(?<k>(?:api[_-]?key|token|secret|passwd|password|passphrase|pwd|authorization|credential|cookie)[a-z0-9_]*["'']?[ \t]*[:=][ \t]*)(?:(?<q>")(?<v>[^"]*)(?<c>"?)|(?<q>'')(?<v>[^'']*)(?<c>''?)|(?<v>[^ \t",;}]+))', $KvEval)
  $s = [regex]::Replace($s, '[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}', '[EMAIL]')
  $s = [regex]::Replace($s, '[0-9a-fA-F]{32,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9+_-])(?=[A-Za-z0-9+_-]*[0-9])(?=[A-Za-z0-9+_-]*[A-Za-z])[A-Za-z0-9+_-]{32,}', '[REDACTED]')
  $s = [regex]::Replace($s, '(?<![A-Za-z0-9+/_\\.~-])(?!/)(?=[A-Za-z0-9+/]*[0-9])(?=[A-Za-z0-9+/]*[a-z])(?=[A-Za-z0-9+/]*[A-Z])[A-Za-z0-9+/]{32,}={0,2}', '[REDACTED]')
  foreach ($u in $script:UserLits) { $s = [regex]::Replace($s, '(?i)(?<![A-Za-z0-9_])' + [regex]::Escape($u) + '(?![A-Za-z0-9_])', '[USER]') }
  foreach ($h in $script:HostLits) { $s = [regex]::Replace($s, '(?i)(?<![A-Za-z0-9_])' + [regex]::Escape($h) + '(?![A-Za-z0-9_])', '[HOST]') }
  $s = [regex]::Replace($s, '[^\x09\x20-\x7E]', '?')
  if ($s.Length -gt 400) { $s = $s.Substring(0, 400) + ' ...[cut]' }
  return $s
}
function Protect-Line([string]$s, [bool]$Probe = $false) {
  try {
    $r = Protect-LineCore $s $Probe
    if ($null -eq $r) { return '[REDACTION-ERROR line dropped]' }
    return [string]$r
  } catch {
    return '[REDACTION-ERROR line dropped]'
  }
}
function Out-L([string]$s) {
  foreach ($part in ("$s" -split "`r?`n")) { $script:Lines.Add((Protect-Line $part)) }
}
function Out-H([string]$t) { Out-L ''; Out-L "== $t ==" }

# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------
function Test-NameDeny([string]$n) { return ($n.ToUpper() -match 'KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL') }
function Test-SafeVal([string]$v) { return ($v -and ($v -match '^[A-Za-z0-9_.:,+-]{1,40}$')) }
function Get-SafeVal($v) {
  if ($null -eq $v) { return 'none' }
  if ($v -is [bool]) { if ($v) { return 'true' } else { return 'false' } }
  if (($v -is [int]) -or ($v -is [long]) -or ($v -is [double]) -or ($v -is [decimal])) { return "$v" }
  if ($v -is [string]) { if (Test-SafeVal $v) { return $v } else { return '[value withheld]' } }
  return '[' + $v.GetType().Name + ']'
}
function Get-EnvState([string]$n) {
  $v = [System.Environment]::GetEnvironmentVariable($n)
  if ($null -eq $v) { return 'unset' }
  if ($v -eq '') { return 'set (empty)' }
  if (($Allow -contains $n) -and (-not (Test-NameDeny $n)) -and (Test-SafeVal $v)) { return "set =$v" }
  return 'set'
}
function Get-NameOk([string]$k) { if ($k -match '^[A-Za-z_$][A-Za-z0-9_.-]{0,80}$') { return $k } else { return '[odd-name]' } }
function Get-EnvNames($obj) {
  $res = @()
  if ($null -eq $obj) { return $res }
  foreach ($p in $obj.PSObject.Properties) {
    $k = Get-NameOk $p.Name
    $v = $p.Value
    $u = $k.ToUpper()
    if (($Allow -contains $k) -and (-not (Test-NameDeny $k)) -and (Test-SafeVal "$v")) { $res += "$k=$v" }
    elseif ($u.EndsWith('_BASE_URL') -or $u.EndsWith('_PROXY')) { $res += ($k + '=<' + (Get-UrlClass "$v") + '>') }
    else { $res += $k }
  }
  return $res
}
function Get-Json([string]$path) {
  try { return (Get-Content -LiteralPath $path -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop) } catch { return $null }
}
function Get-Props($obj) { if ($null -eq $obj) { return @() } return @($obj.PSObject.Properties | ForEach-Object { $_.Name }) }
function Test-RouterText([string]$s) { if (-not $s) { return $false } $l = $s.ToLower(); return ($l.Contains('llm_router') -or $l.Contains('llm-router') -or $l.Contains('llm-routing')) }
function Get-Count($v) { if ($null -eq $v) { return 0 } return @($v).Count }

# Stop-Tree: end the process tree of a process THIS SCRIPT started. It goes by process id and
# parent process id only, never by name. It works on Windows PowerShell 5.1, where
# Process.Kill($true) does not exist. A process counts as a child only when it was created inside
# the life of its parent ($t0..$t1), so a re-used process id cannot pull in a stranger.
function Stop-Tree($proc, [datetime]$t0, [datetime]$t1) {
  $ids = New-Object System.Collections.Generic.List[int]
  try {
    $all = @(Get-CimInstance -ClassName Win32_Process -Property ProcessId, ParentProcessId, CreationDate -ErrorAction Stop)
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue(@([int]$proc.Id, $t0, $t1))
    while ($queue.Count -gt 0) {
      $it = $queue.Dequeue()
      foreach ($c in $all) {
        if (($null -ne $c.CreationDate) -and ([int]$c.ParentProcessId -eq $it[0]) -and ([int]$c.ProcessId -ne $it[0]) -and ($c.CreationDate -ge $it[1]) -and ($c.CreationDate -le $it[2]) -and (-not $ids.Contains([int]$c.ProcessId))) {
          $ids.Add([int]$c.ProcessId)
          $queue.Enqueue(@([int]$c.ProcessId, $c.CreationDate.AddSeconds(-1), (Get-Date).AddSeconds(1)))
        }
      }
    }
  } catch { }
  try { if (-not $proc.HasExited) { $proc.Kill() } } catch { }
  foreach ($id in $ids) { try { Stop-Process -Id $id -Force -ErrorAction Stop } catch { } }
}

# Invoke-Limited: run one program with a hard time limit and a cap on the captured output.
# Returns Out, Rc, Ms, TimedOut, Cut. The output is read in small pieces, never "to the end":
#   - at most $LrdCap characters per stream are kept; a program that floods is ended at the cap;
#   - at the time limit the whole process tree is ended;
#   - when the program has ended but a child it left behind keeps the output pipe open, reading
#     stops 1 s after the end and that child is ended too. Nothing waits on such a pipe.
function Invoke-Limited([string]$File, [string]$Arguments, [int]$Seconds) {
  $r = @{ Out = ''; Rc = -1; Ms = 0; TimedOut = $false; Err = ''; Cut = $false }
  try {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    if ($File -match '\.(cmd|bat)$') {
      $psi.FileName = $env:ComSpec
      $psi.Arguments = '/d /c ""' + $File + '" ' + $Arguments + '"'
    } else {
      $psi.FileName = $File
      $psi.Arguments = $Arguments
    }
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.RedirectStandardInput = $true
    $psi.CreateNoWindow = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    $psi.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'
    $psi.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'
    $psi.EnvironmentVariables['NO_COLOR'] = '1'
    $t0 = (Get-Date).AddSeconds(-1)
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $p = [System.Diagnostics.Process]::Start($psi)
    $p.StandardInput.Close()
    $rd = @($p.StandardOutput, $p.StandardError)
    $bf = @((New-Object char[] 8192), (New-Object char[] 8192))
    $sb = @((New-Object System.Text.StringBuilder), (New-Object System.Text.StringBuilder))
    $tk = @($rd[0].ReadAsync($bf[0], 0, 8192), $rd[1].ReadAsync($bf[1], 0, 8192))
    $open = @($true, $true)
    $exitAt = -1
    $stray = $false
    $limit = $Seconds * 1000
    while ($true) {
      $moved = $false
      for ($i = 0; $i -lt 2; $i++) {
        if ($open[$i] -and $tk[$i].IsCompleted) {
          $n = 0
          try { $n = $tk[$i].Result } catch { $n = 0 }
          if ($n -le 0) { $open[$i] = $false }
          else {
            $moved = $true
            $room = $LrdCap - $sb[$i].Length
            if ($room -gt 0) { [void]$sb[$i].Append($bf[$i], 0, [Math]::Min($n, $room)) }
            if ($sb[$i].Length -ge $LrdCap) { $r.Cut = $true }
            else { $tk[$i] = $rd[$i].ReadAsync($bf[$i], 0, 8192) }
          }
        }
      }
      if ($r.Cut) { break }
      $gone = $p.HasExited
      if ($gone -and (-not $open[0]) -and (-not $open[1])) { break }
      if ($sw.ElapsedMilliseconds -ge $limit) { $r.TimedOut = $true; break }
      if ($gone) {
        if ($exitAt -lt 0) { $exitAt = $sw.ElapsedMilliseconds }
        elseif (($sw.ElapsedMilliseconds - $exitAt) -ge 1000) { $stray = $true; break }
      }
      if (-not $moved) { Start-Sleep -Milliseconds 15 }
    }
    if ($r.TimedOut -or $r.Cut -or $stray) {
      Stop-Tree $p $t0 ((Get-Date).AddSeconds(1))
      try { [void]$p.WaitForExit(3000) } catch { }
    }
    $sw.Stop()
    $r.Ms = $sw.ElapsedMilliseconds
    try { if ($p.HasExited -and (-not $r.TimedOut)) { $r.Rc = $p.ExitCode } } catch { }
    $r.Out = ($sb[0].ToString() + "`n" + $sb[1].ToString()).Replace([string][char]0, '').Trim()
    try { $p.Dispose() } catch { }
  } catch {
    $r.Err = $_.Exception.GetType().Name
  }
  return $r
}
function Format-Run($r, [int]$Seconds) {
  if ($r.Err) { return "could not start ($($r.Err))" }
  if ($r.TimedOut) { return "TIMED OUT after ${Seconds}s (killed)" }
  $first = (@($r.Out -split "`r?`n") | Where-Object { $_.Trim() -ne '' } | Select-Object -First 1)
  if (-not $first) { $first = '<no output>' }
  if ($first.Length -gt 100) { $first = $first.Substring(0, 100) }
  $slow = ''
  if ($r.Ms -ge 3000) { $slow = ' SLOW' }
  if ($r.Cut) { $slow += ' OUTPUT-CUT-AT-64KB' }
  return ('{0} [rc={1} {2:N2}s{3}]' -f $first, $r.Rc, ($r.Ms / 1000.0), $slow)
}
function Get-AllCmd([string]$name) {
  $res = @()
  foreach ($c in @(Get-Command -Name $name -All -CommandType Application -ErrorAction SilentlyContinue)) {
    if ($c.Source -and ($res -notcontains $c.Source)) { $res += $c.Source }
  }
  # the comma keeps a list of ONE path a list: without it PowerShell hands back a bare string and
  # $all[0] is then its first character (found by the CI canary run, 2026-12-18)
  return ,$res
}
function Test-StoreStub([string]$p) { return ($p -match '\\WindowsApps\\') }
function Get-Ge311([string]$text) {
  $m = [regex]::Match("$text", '(\d+)\.(\d+)')
  if (-not $m.Success) { return 'unknown' }
  $maj = [int]$m.Groups[1].Value; $min = [int]$m.Groups[2].Value
  if (($maj -gt 3) -or (($maj -eq 3) -and ($min -ge 11))) { return 'yes' }
  return 'NO'
}
function Get-HookStamp([string]$path) {
  try {
    foreach ($line in @(Get-Content -LiteralPath $path -TotalCount 5 -ErrorAction Stop)) {
      $m = [regex]::Match($line, 'llm[_-]router-hook-version:\s*(\d+)')
      if ($m.Success) { return $m.Groups[1].Value }
    }
    return 'none'
  } catch { return 'unreadable' }
}
function Split-Cmd([string]$cmd) {
  $toks = @()
  foreach ($m in [regex]::Matches("$cmd", '"([^"]*)"|(\S+)')) {
    if ($m.Groups[1].Success) { $toks += $m.Groups[1].Value } else { $toks += $m.Groups[2].Value }
  }
  return $toks
}
function Test-CmdExists([string]$c) {
  if (-not $c) { return $false }
  $x = [System.Environment]::ExpandEnvironmentVariables($c)
  if ($x.Contains('\') -or $x.Contains('/')) { return (Test-Path -LiteralPath $x) }
  return ($null -ne (Get-Command -Name $x -ErrorAction SilentlyContinue))
}
function Get-PkgHooksDir([string]$interp) {
  if (-not $interp) { return '' }
  $d = Split-Path -Parent $interp
  foreach ($cand in @((Join-Path (Split-Path -Parent $d) 'Lib\site-packages\llm_router\hooks'), (Join-Path $d 'Lib\site-packages\llm_router\hooks'))) {
    if (Test-Path -LiteralPath $cand) { return $cand }
  }
  return ''
}
function Show-Mcp([string]$name, $e, [string]$where) {
  $cmd = "$($e.command)"
  $shown = @()
  # Only flags and a fixed list of words are printed. Any other argument (a path, a URL, a token,
  # a host) is printed as [ARG]: an argument value is never shown.
  foreach ($a in @($e.args | Select-Object -First 8)) {
    $a = "$a"
    $isFlag = ($a -cmatch '^-{1,2}[A-Za-z][A-Za-z0-9-]{0,30}$')
    $isKnown = ((@('run','serve','mcp','server','stdio','tool','uvx','python','python3') -ccontains $a) -or ($a -cmatch '^llm[_-]rout(er|ing)([._-][a-z][a-z0-9_]{0,20}){0,2}$'))
    if ($isFlag -or $isKnown) { $shown += $a } else { $shown += '[ARG]' }
  }
  if (@($e.args).Count -gt 8) { $shown += ('(+' + (@($e.args).Count - 8) + ' more)') }
  $cmdS = '(none)'
  if ($cmd) { if (($cmd -match '^[A-Za-z0-9_./:@~ \\-]{1,300}$') -and (-not $cmd.Contains('://'))) { $cmdS = $cmd } else { $cmdS = '[CMD]' } }
  $argS = '(none)'
  if ($shown.Count -gt 0) { $argS = ($shown -join ' ') }
  $exists = 'no'
  if (Test-CmdExists $cmd) { $exists = 'yes' }
  $line = "  ${where}: $(Get-NameOk $name) command=$cmdS args=$argS command_exists=$exists env_names=[" + ((Get-EnvNames $e.env) -join ', ') + ']'
  if ($e.url) { $line += ' url=<' + (Get-UrlClass "$($e.url)") + '>' }
  Out-L $line
  $script:Facts['mcp_registered'] = 'yes'
  if ($cmd) { $script:Facts['mcp_cmd'] = $cmdS; $script:Facts['mcp_cmd_exists'] = $exists }
}
function Get-McpVerdict($lst) {
  $n = 0; $hit = $false
  foreach ($it in @($lst)) {
    if ($null -eq $it) { continue }
    $n++
    $txt = "$($it.serverName) " + (@($it.serverCommand) -join ' ')
    if ($it -is [string]) { $txt = $it }
    if (Test-RouterText $txt) { $hit = $true }
  }
  return @($n, $hit)
}
function Show-Managed($d, [string]$label) {
  $script:Facts['managed_present'] = 'yes'
  if ($null -eq $d) { $script:Facts['managed_unread'] = 'yes'; Out-L "  ${label}: present but not readable as a JSON object"; return }
  Out-L ("  ${label}: top-level keys: " + ((Get-Props $d | Sort-Object | ForEach-Object { Get-NameOk $_ }) -join ', '))
  $shown = @()
  $props = Get-Props $d
  foreach ($k in @('disableAllHooks','allowManagedHooksOnly','allowManagedMcpServersOnly','allowManagedPermissionRulesOnly','disableAutoMode','allowAllClaudeAiMcps','enableAllProjectMcpServers','disableClaudeAiConnectors','disableSkillShellExecution','disableWorkflows','forceLoginMethod','managedSourcesBehavior','disableBypassPermissionsMode')) {
    if ($props -contains $k) { $shown += ($k + '=' + (Get-SafeVal $d.$k)) }
  }
  if ($props -contains 'strictPluginOnlyCustomization') {
    $spc = $d.strictPluginOnlyCustomization
    if ($spc -is [bool]) { $shown += ('strictPluginOnlyCustomization=' + (Get-SafeVal $spc)) } else { $shown += ('strictPluginOnlyCustomization=[' + ((@($spc) | Where-Object { Test-SafeVal "$_" }) -join ',') + ']') }
    if (($spc -eq $true) -or (@($spc) -contains 'hooks') -or (@($spc) -contains 'mcp')) { $script:Facts['hooks_disabled_by_policy'] = 'yes' }
  }
  if ($props -contains 'permissions') {
    $pm = $d.permissions
    foreach ($k in @('defaultMode','disableBypassPermissionsMode')) { if ((Get-Props $pm) -contains $k) { $shown += ("permissions.$k=" + (Get-SafeVal $pm.$k)) } }
    $shown += ('permissions.allow=' + (Get-Count $pm.allow) + ' deny=' + (Get-Count $pm.deny) + ' ask=' + (Get-Count $pm.ask))
  }
  foreach ($k in @('forceLoginOrgUUID','apiKeyHelper','awsAuthRefresh','awsCredentialExport','statusLine','model','availableModels')) { if ($props -contains $k) { $shown += "$k=present" } }
  if ($props -contains 'forceLoginGatewayUrl') { $shown += ('forceLoginGatewayUrl=<' + (Get-UrlClass "$($d.forceLoginGatewayUrl)") + '>') }
  foreach ($k in @('strictKnownMarketplaces','blockedMarketplaces','allowedHttpHookUrls','httpHookAllowedEnvVars','enabledMcpjsonServers','disabledMcpjsonServers')) { if ($props -contains $k) { $shown += ("$k entries=" + (Get-Count $d.$k)) } }
  if ($shown.Count -gt 0) { Out-L ("  ${label}: restricting keys: " + ($shown -join '; ')) } else { Out-L "  ${label}: none of the hook / MCP / login / permission restriction keys is set" }
  if (($d.disableAllHooks -eq $true) -or ($d.allowManagedHooksOnly -eq $true)) { $script:Facts['hooks_disabled_by_policy'] = 'yes' }
  if ($props -contains 'deniedMcpServers') {
    $v = Get-McpVerdict $d.deniedMcpServers
    Out-L ("  ${label}: deniedMcpServers entries=$($v[0]) -> llm_router DENIED=" + $(if ($v[1]) { 'yes' } else { 'no' }))
    if ($v[1]) { $script:Facts['mcp_blocked_by_policy'] = 'yes' }
  }
  if ($props -contains 'allowedMcpServers') {
    $v = Get-McpVerdict $d.allowedMcpServers
    Out-L ("  ${label}: allowedMcpServers entries=$($v[0]) -> llm_router allowed=" + $(if ($v[1]) { 'yes' } else { 'no (an allowlist that does not name it blocks it)' }))
    if (-not $v[1]) { $script:Facts['mcp_blocked_by_policy'] = 'yes' }
  }
  if ($props -contains 'managedMcpServers') { Out-L ("  ${label}: managedMcpServers entries=" + (Get-Count (Get-Props $d.managedMcpServers))) }
  if ($props -contains 'hooks') { Out-L ("  ${label}: managed hooks: " + ((Get-Props $d.hooks | ForEach-Object { (Get-NameOk $_) + '=' + (Get-Count $d.hooks.$_) }) -join ', ')) }
  if ($props -contains 'env') { Out-L ("  ${label}: managed env NAMES: " + ((Get-EnvNames $d.env) -join ', ')) }
  if ($props -contains 'mcpServers') { Out-L ("  ${label}: mcpServers entries=" + (Get-Count (Get-Props $d.mcpServers)) + ' llm_router=' + $(if (@(Get-Props $d.mcpServers | Where-Object { $RouterNames -contains $_ }).Count -gt 0) { 'yes' } else { 'no' })) }
}
function Get-LogCategory([string]$l) {
  $l = "$l".ToLower()
  if ($l -match 'timed out|timeout|timeoutexpired|deadline') { return 'timeout' }
  if ($l -match 'proxyerror|407|proxy') { return 'proxy' }
  if ($l -match 'ssl|certificate|cert_|tls') { return 'tls' }
  if ($l -match 'connection refused|econnrefused|connecterror|connection reset|unreachable|getaddrinfo|10061') { return 'connect' }
  if ($l -match 'permissionerror|permission denied|eacces|eperm|access is denied') { return 'permission' }
  if ($l -match 'no module named|modulenotfounderror|importerror') { return 'import' }
  if ($l -match 'filenotfounderror|no such file|enoent|cannot find the') { return 'not_found' }
  if ($l -match 'jsondecodeerror|expecting value') { return 'json' }
  if ($l -match 'unicodeencodeerror|unicodedecodeerror|charmap') { return 'encoding' }
  if ($l -match '401|403|unauthorized|forbidden') { return 'auth' }
  if ($l -match '429|rate limit|quota') { return 'rate_limit' }
  if ($l -match 'database is locked|sqlite') { return 'sqlite' }
  return 'other'
}
# A field value from a log is printed only when it has the shape of an identifier the router writes.
# Anything else (it can be prompt text or an internal name) is printed as "?".
$ToolNames = @('Bash','Read','Edit','Write','MultiEdit','NotebookEdit','Glob','Grep','LS','Task','Agent','WebFetch','WebSearch','TodoWrite','Skill','ToolSearch')
$PubMods = @('llm_router','mcp','httpx','httpcore','anyio','pydantic','pydantic_core','yaml','litellm','anthropic','openai','tiktoken','dotenv','rich','click','aiosqlite','sqlite3','_sqlite3','ssl','_ssl','certifi','requests','urllib3','google','ollama','tomllib','tomli','typing_extensions','jsonschema','keyring','psutil','uvicorn','starlette','aiohttp','numpy')
function Get-OkName($v) { $t = "$v"; if ($t -cmatch '^[a-z][a-z0-9_-]{0,30}$') { return $t } return '?' }
function Get-OkTs($v) {
  if ($v -is [datetime]) { return $v.ToString('yyyy-MM-ddTHH:mm:ss') }
  $t = "$v"
  if ($t -match '^\d{4}-\d{2}-\d{2}[T ][0-9:.,+Z-]{1,24}$') { return $t }
  return '?'
}
function Get-OkTool($v) {
  $t = "$v"
  if (-not $t) { return '-' }
  if ($t -match '^mcp__llm[_-]router__') { return 'mcp:llm_router' }
  if ($t -match '^mcp__') { return 'mcp' }
  if ($ToolNames -ccontains $t) { return $t }
  return '?'
}
function Get-OkMod($v) {
  $t = "$v"
  $top = @($t -split '\.')[0]
  if (($PubMods -ccontains $top) -and ($t -match '^[A-Za-z0-9_.]{1,60}$')) { return $t }
  return '[other]'
}
# File and directory names that llm-router itself creates in its state dir. Only these names are
# printed. Any other name there (it can name a project, a client or a person) is only counted.
$StateNames = @('.env','routing.yaml','authority','proxy_default.json','seats.json','hook_errors.log','hook_latency.jsonl',
  'fail_open.jsonl','proxy_calls.jsonl','intercepts.jsonl','usage.db','usage.json','install_receipt.json','install-manifest.json',
  'cli_path.json','cli_path.json.lock','session_spend.json','session_budget.json','savings_log.jsonl','session_id.txt',
  'north_star_units.jsonl','agent_calls.json','usage_refresh_spawn.txt','usage_outcomes.jsonl','session_start.txt',
  'session_prompt_counts.json','response-router.log','pins.json','models.json','model_tracking.jsonl','learned_routes.json',
  'last_summary.ansi','examples.jsonl','edit_outcomes.jsonl','current_session.json','codex_session.json','codex_last_flush.txt',
  'gemini_session.json','gemini_last_flush.txt','opencode_session.json','opencode_last_flush.txt','auto-route-debug.log',
  'agent_route_codex_refusals.json','agent_route_codex_budget.json','agent_calls_ledger.jsonl','router.log','proxy.log',
  'live','logs','projects','models','backups','workspace','verify_queue','source','rules','quarantine','hooks','agent-results','claude-home','venv','bin')
# Get-NpmPkgVersion: version of the npm package that owns a command, read from its package.json
# ('' = not found). Reads files only; the command itself is never executed.
function Get-NpmPkgVersion([string]$cmdPath, [string]$name) {
  try {
    $d = Split-Path -Parent $cmdPath
    $cands = @()
    foreach ($g in @((Join-Path $d "node_modules\@*\$name*\package.json"), (Join-Path $d "node_modules\$name*\package.json"))) {
      foreach ($x in @(Get-Item -Path $g -ErrorAction SilentlyContinue)) { $cands += $x.FullName }
    }
    $u = $d
    for ($k = 0; ($k -lt 4) -and $u; $k++) {
      $pj = Join-Path $u 'package.json'
      if (Test-Path -LiteralPath $pj) { $cands += $pj }
      $u = Split-Path -Parent $u
    }
    foreach ($pj in $cands) {
      $j = Get-Json $pj
      if ($j -and ("$($j.name)" -like "*$name*") -and ("$($j.version)" -match '^[0-9A-Za-z.+-]{1,40}$')) { return "$($j.version)" }
    }
  } catch { }
  return ''
}

# ---------------------------------------------------------------------------------------------
# Self-test of the redaction, before anything is collected. A fixed line with a fake key, a fake
# e-mail, other-user paths, a URL host, a password and fake user / host / home literals goes in; the
# exact redacted line must come out. A forced error must give the "line dropped" marker (fail closed).
# On any difference the script stops: it never prints a report that it could not redact.
$stSave = @($script:UserLits, $script:HostLits, $script:HomeLits, $script:NetHosts)
$script:UserLits = @('lrdselfuser'); $script:HostLits = @('lrdselfhost'); $script:HomeLits = @('C:\lrd\selfhome'); $script:NetHosts = @()
$stIn = 'k sk-ant-api03-LRDselfTEST0123456789abcd m jane.doe@corp.example p /home/jane.doe/x C:\Users\Jane.Doe\y C:\lrd\selfhome\z u http://proxy.corp.example:3128/q w password=hunter2 b Basic dXNlcjpwYXNzd29yZA== i lrdselfuser@lrdselfhost'
$stWant = 'k [REDACTED] m [EMAIL] p /home/[USER]/x C:\Users\[USER]\y ~\z u http://[NET-HOST]:3128/q w password=[REDACTED] b Basic [REDACTED] i [USER]@[HOST]'
$stGot = Protect-Line $stIn
$stProbe = Protect-Line 'probe' $true
$script:UserLits = $stSave[0]; $script:HostLits = $stSave[1]; $script:HomeLits = $stSave[2]; $script:NetHosts = $stSave[3]
$stOk = (($stGot -ceq $stWant) -and ($stProbe -ceq '[REDACTION-ERROR line dropped]'))
$stHomeOk = $true
if ($UserHome) { $stHomeOk = ((Protect-Line "$UserHome\x").IndexOf($UserHome, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) }
if (-not ($stOk -and $stHomeOk)) {
  Write-Output 'llm-router-diag: the redaction self-test FAILED on this PowerShell. Refusing to run, because the output could not be redacted. Nothing was collected.'
  Write-Output "self-test detail (the fixed test line only; no data of this machine): got=[$stGot] probe=[$stProbe] home_check=$stHomeOk"
  Write-Output '== END == lines=3 complete=NO (redaction self-test failed)'
  return
}

Out-L ("llm-router diagnostic v$LrdVersion (PowerShell)  (read-only, no network)  run at " + (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mmZ'))
Out-L $LrdFileHint
Out-L 'Redacted: keys/tokens -> [REDACTED], e-mail -> [EMAIL], home -> ~, any user name in a path -> [USER], host -> [HOST], URL host -> [NET-HOST]. Env values are not printed.'

# ------------------------------------------------------------------------------------------- 1
Out-H '1 SYSTEM'
$osCaption = ''
try { $osCaption = (Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction Stop).Caption } catch { $osCaption = '' }
Out-L ("os: Windows $osCaption version=" + [System.Environment]::OSVersion.Version.ToString() + "  arch: $env:PROCESSOR_ARCHITECTURE")
Out-L ("shell: PowerShell " + $PSVersionTable.PSVersion.ToString() + " edition=" + $PSVersionTable.PSEdition + "  execution_policy=" + (Get-ExecutionPolicy) + " (not changed by this script)")
Out-L ("locale: culture=" + (Get-Culture).Name + " console_codepage=" + [Console]::OutputEncoding.CodePage + " PYTHONUTF8=" + (Get-EnvState 'PYTHONUTF8'))
Out-L ("wsl.exe on PATH: " + $(if (Get-AllCmd 'wsl') { 'yes (not run)' } else { 'no' }) + "   git-bash on PATH: " + $(if (Get-AllCmd 'bash') { 'yes' } else { 'no' }) + "   inside_claude_code_session: " + $(if ($env:CLAUDECODE) { 'yes' } else { 'no' }))

# ------------------------------------------------------------------------------------------- 2
Out-H '2 PYTHON / PIP / PIPX / UV'
$Py311Any = 'no'
$AllPy = @()
foreach ($t in @('python','python3','py','pip','pip3','pipx','uv')) {
  $all = Get-AllCmd $t
  if ($all.Count -eq 0) { Out-L ("{0,-8} not on PATH" -f $t); continue }
  $k = 0
  foreach ($p in $all) {
    $k++
    if ($k -gt 4) { continue }
    if (Test-StoreStub $p) { Out-L ("{0,-8} {1} -> Microsoft Store alias stub: not run (it would open the Store)" -f $t, $p); continue }
    $r = Invoke-Limited $p '--version' 10
    $txt = Format-Run $r 10
    Out-L ("{0,-8} {1} -> {2}" -f $t, $p, $txt)
    if (@('python','python3') -contains $t) { $AllPy += $p; if ((Get-Ge311 $txt) -eq 'yes') { $Py311Any = 'yes' } }
  }
  if ($all.Count -gt 4) { Out-L ("         ... $($all.Count) in total, first 4 shown") }
}
Out-L "a python >= 3.11 is on PATH: $Py311Any   (llm-routing requires Python >= 3.11)"
$RouterAll = Get-AllCmd 'llm-router'
$RouterCmd = ''
if ($RouterAll.Count -gt 0) { $RouterCmd = $RouterAll[0] }
$RouterInterp = ''; $PythonOk = 'unknown'; $RouterKind = 'not-found'
if ($RouterCmd) {
  $RouterKind = 'launcher exe'
  if ($RouterCmd -match '\.(cmd|bat)$') { $RouterKind = 'cmd shim (npm wrapper?)' }
  try {
    $bytes = [System.IO.File]::ReadAllBytes($RouterCmd)
    if ($bytes.Length -lt 5000000) {
      $txt = [System.Text.Encoding]::GetEncoding(28591).GetString($bytes)
      $ms = [regex]::Matches($txt, '#!"?([A-Za-z]:\\[^\r\n"]{1,260}?python[^\r\n"\\]{0,12}\.exe)')
      if ($ms.Count -gt 0) { $RouterInterp = $ms[$ms.Count - 1].Groups[1].Value }
    }
  } catch { }
  if (-not $RouterInterp) {
    $d = Split-Path -Parent $RouterCmd
    foreach ($cand in @((Join-Path $d 'python.exe'), (Join-Path (Split-Path -Parent $d) 'python.exe'))) { if ((-not $RouterInterp) -and (Test-Path -LiteralPath $cand)) { $RouterInterp = $cand } }
  }
  Out-L "llm-router command: $RouterCmd"
  Out-L "  kind: $RouterKind"
  if ($RouterInterp) {
    if (Test-Path -LiteralPath $RouterInterp) {
      $r = Invoke-Limited $RouterInterp '--version' 10
      $txt = Format-Run $r 10
      $PythonOk = Get-Ge311 $txt
      Out-L "  runs on: $RouterInterp -> $txt  (>= 3.11 required: $PythonOk)"
    } else {
      $PythonOk = 'NO (interpreter missing)'
      Out-L "  runs on: $RouterInterp -> INTERPRETER DOES NOT EXIST (the command cannot start)"
    }
  } else { Out-L '  runs on: interpreter not determined from the launcher' }
} else { Out-L 'llm-router command: not on PATH' }

# ------------------------------------------------------------------------------------------- 3
Out-H '3 INSTALLATIONS OF LLM-ROUTER'
$NInst = 0; $WrongPkg = 'no'; $RightVer = ''; $InstallMethod = 'none-found'; $Editable = $false
$SiteDirs = @()
function Add-Site([string]$p) { if ($p -and (Test-Path -LiteralPath $p) -and ($script:SiteDirsL -notcontains $p.ToLower())) { $script:SiteDirsL += $p.ToLower(); $script:SiteDirs += $p } }
$script:SiteDirsL = @(); $script:SiteDirs = @()
foreach ($py in @($AllPy + @($RouterInterp))) {
  if (-not $py) { continue }
  $d = Split-Path -Parent $py
  Add-Site (Join-Path $d 'Lib\site-packages')
  Add-Site (Join-Path (Split-Path -Parent $d) 'Lib\site-packages')
}
foreach ($g in @("$env:APPDATA\Python\Python3*\site-packages", "$UserHome\pipx\venvs\*\Lib\site-packages", "$env:LOCALAPPDATA\pipx\pipx\venvs\*\Lib\site-packages", "$UserHome\.local\pipx\venvs\*\Lib\site-packages", "$env:APPDATA\uv\tools\*\Lib\site-packages", "$env:LOCALAPPDATA\Programs\Python\Python3*\Lib\site-packages", "C:\Python3*\Lib\site-packages")) {
  foreach ($x in @(Get-Item -Path $g -ErrorAction SilentlyContinue)) { Add-Site $x.FullName }
}
foreach ($sd in $script:SiteDirs) {
  foreach ($di in @(Get-ChildItem -LiteralPath $sd -Directory -Filter 'llm_rout*.dist-info' -ErrorAction SilentlyContinue)) {
    $NInst++
    $bn = $di.Name -replace '\.dist-info$', ''
    $inst = ''
    try { $inst = (Get-Content -LiteralPath (Join-Path $di.FullName 'INSTALLER') -TotalCount 1 -ErrorAction Stop).Trim() } catch { $inst = '' }
    $ed = 'no'
    $du = Get-Json (Join-Path $di.FullName 'direct_url.json')
    if ($du) { if ($du.dir_info.editable) { $ed = "yes url=$($du.url)"; $Editable = $true } else { $ed = 'no (direct-url install)' } }
    $tag = ''
    if ($bn -like 'llm_router-*') { $WrongPkg = 'yes'; $tag = '   <-- WRONG PACKAGE: unrelated PyPI project, not llm-routing' }
    if ($bn -like 'llm_routing-*') { if ((-not $RightVer) -or ($RouterInterp -and $sd.ToLower().StartsWith((Split-Path -Parent (Split-Path -Parent $RouterInterp)).ToLower()))) { $RightVer = ($bn -replace '^llm_routing-', '') } }
    Out-L ("dist-info: $($di.FullName)  installer=$(Get-SafeVal $inst) editable=$ed$tag")
  }
}
foreach ($nm in @('llm-routing','llm-router')) {
  $pj = Join-Path "$env:APPDATA\npm\node_modules\$nm" 'package.json'
  if (Test-Path -LiteralPath $pj) { $j = Get-Json $pj; $NInst++; Out-L ("npm global package on disk: $env:APPDATA\npm\node_modules\$nm version=" + (Get-SafeVal $j.version)) }
}
$CcDir = "$UserHome\.claude"
if ($env:CLAUDE_CONFIG_DIR) { $CcDir = $env:CLAUDE_CONFIG_DIR }
$RtClaudeDir = "$UserHome\.claude"
if ($env:LLM_ROUTER_CLAUDE_DIR) { $RtClaudeDir = $env:LLM_ROUTER_CLAUDE_DIR } elseif ($env:LLM_ROUTER_HOME) { $RtClaudeDir = Join-Path $env:LLM_ROUTER_HOME 'claude-home' }
$StateDir = "$UserHome\.llm-router"
if ($env:LLM_ROUTER_HOME) { $StateDir = $env:LLM_ROUTER_HOME }
$plug = @(Get-ChildItem -Path "$CcDir\plugins\cache\*\llm-router*", "$CcDir\plugins\cache\*\*\llm-router*", "$CcDir\plugins\marketplaces\*llm-router*" -ErrorAction SilentlyContinue | Select-Object -First 4)
if ($plug.Count -gt 0) { $NInst++; Out-L ("Claude Code plugin on disk: " + (($plug | ForEach-Object { $_.FullName }) -join ' ; ')) } else { Out-L 'Claude Code plugin on disk: none' }
if (Test-Path -LiteralPath "$StateDir\live") { Out-L "live source checkout: $StateDir\live exists (developer install)" }
if ($RouterAll.Count -gt 1) { Out-L ("OTHER llm-router commands later on PATH: " + (($RouterAll | Select-Object -Skip 1) -join ' ; ')) }
if ($RouterCmd) {
  if ($RouterCmd -match '\\pipx\\') { $InstallMethod = 'pipx' }
  elseif (($RouterCmd -match '\\uv\\tools\\') -or ($RouterInterp -match '\\uv\\tools\\')) { $InstallMethod = 'uv-tool' }
  elseif ($RouterCmd -match '\\npm\\') { $InstallMethod = 'npm-wrapper' }
  elseif ($RouterInterp -match '\\pipx\\') { $InstallMethod = 'pipx' }
  elseif ($RouterInterp -and (Test-Path -LiteralPath (Join-Path (Split-Path -Parent (Split-Path -Parent $RouterInterp)) 'pyvenv.cfg'))) { $InstallMethod = 'pip-venv' }
  elseif ($RouterInterp) { $InstallMethod = 'pip-system-or-user' }
  else { $InstallMethod = 'unknown-launcher' }
  if ($Editable) { $InstallMethod += '+editable' }
}
Out-L ("installations found: $NInst   install_method (PATH command): $InstallMethod   llm-routing version: " + $(if ($RightVer) { $RightVer } else { 'not found' }) + "   wrong package present: $WrongPkg")
if ($NInst -gt 1) { Out-L 'FINDING: more than one installation on this machine.' }
if ($WrongPkg -eq 'yes') { Out-L 'FINDING: the PyPI project "llm-router" is installed. The real package is "llm-routing".' }

# ------------------------------------------------------------------------------------------- 4
Out-H '4 COMMANDS ON PATH'
$ClaudeVer = ''; $CodexPresent = 'no'; $OllamaPresent = 'no'; $RouterVersionLine = ''
foreach ($t in @('llm-router','claude','codex','gemini','ollama')) {
  $all = Get-AllCmd $t
  if ($all.Count -eq 0) { Out-L ("{0,-10} not on PATH" -f $t); continue }
  $first = $all[0]
  if ($t -eq 'ollama') { $OllamaPresent = 'yes'; Out-L ("{0,-10} {1}  (version not run: 'ollama list' is the only Ollama command this script runs; see section 12)" -f $t, $first) }
  elseif (@('codex','gemini') -contains $t) {
    # Never executed: 'codex --version' writes under ~/.codex. The version comes from package metadata.
    if ($t -eq 'codex') { $CodexPresent = 'yes' }
    $pv = Get-NpmPkgVersion $first $t
    if ($pv) { Out-L ("{0,-10} {1} -> version {2} (read from package.json; the command was not run)" -f $t, $first, $pv) }
    else { Out-L ("{0,-10} {1} -> version: not run (would write state)" -f $t, $first) }
  }
  elseif (($t -eq 'llm-router') -and ($WrongPkg -eq 'yes') -and (-not $RightVer)) { Out-L ("{0,-10} {1}  (--version not run: the command belongs to the wrong package)" -f $t, $first) }
  else {
    $lim = 10
    if ($t -eq 'llm-router') { $lim = 20 }
    $r = Invoke-Limited $first '--version' $lim
    $txt = Format-Run $r $lim
    Out-L ("{0,-10} {1} -> {2}" -f $t, $first, $txt)
    $verOnly = ($txt -replace ' \[rc=.*$', '')
    if ($t -eq 'llm-router') { $RouterVersionLine = $verOnly }
    if ($t -eq 'claude') { $ClaudeVer = $verOnly }
  }
  foreach ($o in @($all | Select-Object -Skip 1 | Select-Object -First 4)) { Out-L "           also: $o" }
}

# ------------------------------------------------------------------------------------------- 5
Out-H '5 CLAUDE CODE AUTH TYPE (no credential is printed)'
Out-L ("claude version: " + $(if ($ClaudeVer) { $ClaudeVer } else { 'claude not on PATH' }))
Out-L ("config dir Claude Code uses: $CcDir (" + $(if ($env:CLAUDE_CONFIG_DIR) { 'from CLAUDE_CONFIG_DIR' } else { 'default' }) + "; exists=" + $(if (Test-Path -LiteralPath $CcDir) { 'yes' } else { 'no' }) + ")")
foreach ($n in @('ANTHROPIC_API_KEY','ANTHROPIC_AUTH_TOKEN','CLAUDE_CODE_OAUTH_TOKEN','CLAUDE_CODE_USE_BEDROCK','CLAUDE_CODE_USE_VERTEX','CLAUDE_CODE_USE_FOUNDRY','AWS_PROFILE','AWS_REGION','AWS_BEARER_TOKEN_BEDROCK','ANTHROPIC_VERTEX_PROJECT_ID','GOOGLE_APPLICATION_CREDENTIALS')) {
  $st = Get-EnvState $n
  if ($st -ne 'unset') { Out-L "  env ${n}: $st" }
}
foreach ($n in @('ANTHROPIC_BASE_URL','ANTHROPIC_BEDROCK_BASE_URL','ANTHROPIC_VERTEX_BASE_URL','ANTHROPIC_FOUNDRY_BASE_URL','OPENAI_BASE_URL','OPENAI_API_BASE','OLLAMA_HOST','OLLAMA_BASE_URL','GEMINI_BASE_URL','GOOGLE_GEMINI_BASE_URL')) {
  $v = [System.Environment]::GetEnvironmentVariable($n)
  if ($null -ne $v) { Out-L ("  env ${n}: " + (Get-UrlClass $v)) } elseif (@('ANTHROPIC_BASE_URL','OPENAI_BASE_URL') -contains $n) { Out-L "  env ${n}: unset" }
}
$credf = Join-Path $CcDir '.credentials.json'
Out-L ("credentials file ${credf}: " + $(if (Test-Path -LiteralPath $credf) { 'present' } else { 'absent' }))
if (Test-Path -LiteralPath $credf) {
  $cj = Get-Json $credf
  if ($cj) {
    Out-L ("  credentials file: top-level key names: " + ((Get-Props $cj | ForEach-Object { Get-NameOk $_ }) -join ', '))
    $o = $cj.claudeAiOauth
    if ($o) {
      $expired = 'unknown'
      if ($o.expiresAt) { try { if ([double]$o.expiresAt -lt [double]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())) { $expired = 'yes' } else { $expired = 'no' } } catch { $expired = 'unknown' } }
      Out-L ("  claudeAiOauth block: present; access=" + $(if ($o.accessToken) { 'yes' } else { 'no' }) + " refresh=" + $(if ($o.refreshToken) { 'yes' } else { 'no' }) + " subscriptionType=" + (Get-SafeVal $o.subscriptionType) + " access_expired=$expired")
      $script:Facts['oauth_file'] = 'yes'; $script:Facts['subscription_type'] = (Get-SafeVal $o.subscriptionType)
    } else { Out-L '  claudeAiOauth block: absent' }
  } else { Out-L '  credentials file: present but not readable as JSON' }
}
$ClaudeJsons = @("$UserHome\.claude.json")
if ($env:CLAUDE_CONFIG_DIR) { $ClaudeJsons += (Join-Path $env:CLAUDE_CONFIG_DIR '.claude.json') }
$rtParent = Join-Path (Split-Path -Parent $RtClaudeDir) '.claude.json'
if ($ClaudeJsons -notcontains $rtParent) { $ClaudeJsons += $rtParent }
$ClaudeJsonObjs = @{}
foreach ($f in $ClaudeJsons) {
  if (Test-Path -LiteralPath $f) {
    $j = Get-Json $f
    $ClaudeJsonObjs[$f] = $j
    if ($j) {
      Out-L ("  ${f}: oauthAccount=" + $(if ($j.oauthAccount) { 'yes' } else { 'no' }) + " primaryApiKey=" + $(if ($j.primaryApiKey) { 'yes' } else { 'no' }) + " hasCompletedOnboarding=" + (Get-SafeVal $j.hasCompletedOnboarding) + " installMethod=" + (Get-SafeVal $j.installMethod))
      if ($j.oauthAccount) { $script:Facts['oauth_account'] = 'yes' }
      if ($j.primaryApiKey) { $script:Facts['primary_api_key'] = 'yes' }
    }
  }
}
Out-L "what llm-router subscription detection reads (claude_creds.read_oauth): on Windows only $UserHome\.claude\.credentials.json -> file $(if (Test-Path -LiteralPath "$UserHome\.claude\.credentials.json") { 'present' } else { 'absent' })"
if ($CcDir -ne "$UserHome\.claude") { Out-L "FINDING: CLAUDE_CONFIG_DIR points elsewhere, but llm-router reads $UserHome\.claude (it does not honour CLAUDE_CONFIG_DIR)." }
Out-L ("  env LLM_ROUTER_CLAUDE_SUBSCRIPTION: " + (Get-EnvState 'LLM_ROUTER_CLAUDE_SUBSCRIPTION') + "   seats.json in state dir: " + $(if (Test-Path -LiteralPath "$StateDir\seats.json") { 'present' } else { 'absent' }))

# ------------------------------------------------------------------------------------------- 6
Out-H '6 CORPORATE NETWORK (proxy / CA)'
$ProxySet = 'no'; $NpLocal = 'no'
foreach ($n in @('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY')) {
  $v = [System.Environment]::GetEnvironmentVariable($n)
  if ($null -eq $v) { Out-L ("  {0,-12} unset" -f $n); continue }
  if ($v -eq '') { Out-L ("  {0,-12} set (empty)" -f $n); continue }
  $ProxySet = 'yes'
  $sch = '(none given)'
  $m = [regex]::Match($v, '^([A-Za-z][A-Za-z0-9+.-]*)://')
  if ($m.Success) { $sch = $m.Groups[1].Value }
  $cr = 'no'
  if ($v -match '^(?:[A-Za-z][A-Za-z0-9+.-]*://)?[^/@]*@') { $cr = 'yes' }
  $cls = Get-UrlClass $v
  $port = 'default'
  $m2 = [regex]::Match($v, '^(?:[A-Za-z][A-Za-z0-9+.-]*://)?(?:[^@/]*@)?(?:\[[^\]]*\]|[^:/?#]*):(\d+)')
  if ($m2.Success) { $port = $m2.Groups[1].Value }
  $hs = '[PROXY-HOST]'
  if ($cls -like 'localhost:*') { $hs = 'localhost' }
  Out-L ("  {0,-12} set scheme={1} credentials={2} host={3} port={4}" -f $n, $sch, $cr, $hs, $port)
}
$npv = [System.Environment]::GetEnvironmentVariable('NO_PROXY')
if ($null -eq $npv) { Out-L '  NO_PROXY     unset' } else {
  $ents = @($npv -split '[,; ]+' | Where-Object { $_ -ne '' })
  $l = 'no'; $i4 = 'no'; $i6 = 'no'; $w = 'no'
  foreach ($e in $ents) {
    $x = $e.ToLower()
    if ($x -eq '*') { $w = 'yes'; $l = 'yes'; $i4 = 'yes'; $i6 = 'yes' }
    elseif (($x -eq 'localhost') -or ($x -eq '.localhost') -or $x.StartsWith('localhost:')) { $l = 'yes' }
    elseif (($x -eq '127.0.0.1') -or $x.StartsWith('127.0.0.1:')) { $i4 = 'yes' }
    elseif ((($x -eq '127.0.0.0/8') -or ($x -eq '127.0.0.1/32')) -and ($i4 -ne 'yes')) { $i4 = 'cidr-only' }
    elseif (($x -eq '::1') -or ($x -eq '[::1]')) { $i6 = 'yes' }
  }
  Out-L "  NO_PROXY     set entries=$($ents.Count) covers_localhost=$l covers_127.0.0.1=$i4 covers_::1=$i6 wildcard=$w"
  if (($l -eq 'yes') -and ($i4 -eq 'yes')) { $NpLocal = 'yes' } elseif (($l -eq 'yes') -or ($i4 -ne 'no')) { $NpLocal = 'partial' }
}
if (($ProxySet -eq 'yes') -and ($NpLocal -ne 'yes')) { Out-L "FINDING: a proxy is set and NO_PROXY does not cover localhost and 127.0.0.1 ($NpLocal). Calls to a local router proxy or to Ollama can be sent to the corporate proxy and fail." }
try {
  $inet = Get-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction Stop
  $sysPort = 'n/a'
  if ($inet.ProxyServer) { $m = [regex]::Match("$($inet.ProxyServer)", ':(\d+)'); if ($m.Success) { $sysPort = $m.Groups[1].Value } }
  Out-L ("  Windows system proxy (WinINET, read from the registry): enabled=" + $(if ($inet.ProxyEnable -eq 1) { 'yes' } else { 'no' }) + " server=" + $(if ($inet.ProxyServer) { "[PROXY-HOST] port=$sysPort" } else { 'none' }) + " pac_script=" + $(if ($inet.AutoConfigURL) { 'yes' } else { 'no' }) + " bypass_has_local=" + $(if ("$($inet.ProxyOverride)" -match '<local>|localhost|127\.0\.0\.1') { 'yes' } else { 'no' }))
  if (($inet.ProxyEnable -eq 1) -or $inet.AutoConfigURL) { $script:Facts['system_proxy'] = 'yes' }
} catch { Out-L '  Windows system proxy: not readable' }
$anyCa = $false
foreach ($n in @('SSL_CERT_FILE','SSL_CERT_DIR','REQUESTS_CA_BUNDLE','CURL_CA_BUNDLE','NODE_EXTRA_CA_CERTS','PIP_CERT','AWS_CA_BUNDLE','GIT_SSL_CAINFO','DENO_CERT','UV_NATIVE_TLS','NODE_TLS_REJECT_UNAUTHORIZED')) {
  $v = [System.Environment]::GetEnvironmentVariable($n)
  if ($null -eq $v) { continue }
  $anyCa = $true
  if ($Allow -contains $n) { Out-L ("  {0,-22} {1}" -f $n, (Get-EnvState $n)); continue }
  # The value is a path that usually carries the organisation name: it is never printed.
  $ex = 'PATH DOES NOT EXIST'
  if ($v -and (Test-Path -LiteralPath $v)) { $ex = 'exists' }
  Out-L ("  {0,-22} set -> [PATH] ({1})" -f $n, $ex)
}
if (-not $anyCa) { Out-L '  custom CA variables: none set' }
foreach ($n in @('PIP_INDEX_URL','PIP_EXTRA_INDEX_URL','UV_INDEX_URL','UV_DEFAULT_INDEX','UV_INDEX','NPM_CONFIG_REGISTRY')) {
  $v = [System.Environment]::GetEnvironmentVariable($n)
  if ($null -ne $v) {
    $h = (Get-UrlHost $v).ToLower()
    if (@('pypi.org','files.pythonhosted.org','registry.npmjs.org') -contains $h) { Out-L "  ${n}: set -> public default index" } else { Out-L "  ${n}: set -> [CUSTOM-HOST] (a private package index: a likely source of a wrong or old package)" }
  }
}
foreach ($pc in @("$env:APPDATA\pip\pip.ini", "$UserHome\pip\pip.ini", "$env:ProgramData\pip\pip.ini", "$UserHome\.npmrc", "$env:APPDATA\uv\uv.toml")) {
  if ($pc -and (Test-Path -LiteralPath $pc)) {
    $ks = @()
    foreach ($line in @(Get-Content -LiteralPath $pc -ErrorAction SilentlyContinue)) {
      $m = [regex]::Match($line, '^\s*(index-url|extra-index-url|proxy|cert|trusted-host|registry|cafile|https-proxy|native-tls|strict-ssl)\b')
      if ($m.Success -and ($ks -notcontains $m.Groups[1].Value)) { $ks += $m.Groups[1].Value }
    }
    Out-L ("  ${pc}: present; keys set: " + $(if ($ks.Count) { $ks -join ' ' } else { 'none of interest' }))
  }
}

# ------------------------------------------------------------------------------------------- 7
Out-H '7 REGISTRATION (hooks / MCP / statusline)'
Out-L ("Claude Code config dir: $CcDir   llm-router installs into: $RtClaudeDir" + $(if ($CcDir -ne $RtClaudeDir) { '   <-- FINDING: DIFFERENT DIRECTORIES (hooks are written where Claude Code does not read them)' } else { '' }))
$HookInterp = ''
$dirsDone = @()
$SettingsSeen = $false
foreach ($sd in @($CcDir, $RtClaudeDir)) {
  if ($dirsDone -contains $sd.ToLower()) { continue }
  $dirsDone += $sd.ToLower()
  $sf = Join-Path $sd 'settings.json'
  if (-not (Test-Path -LiteralPath $sf)) { Out-L "${sf}: absent"; continue }
  $SettingsSeen = $true
  $d = Get-Json $sf
  if ($null -eq $d) { $script:Facts['config_unread'] = 'yes'; Out-L "${sf}: present but not readable as JSON (a broken settings.json disables every hook in it)"; continue }
  Out-L ("${sf}: top-level keys: " + ((Get-Props $d | Sort-Object | ForEach-Object { Get-NameOk $_ }) -join ', '))
  $nRouter = 0; $nOther = 0; $bad = 0; $stale = 0; $prefixes = @(); $evs = @()
  foreach ($ev in (Get-Props $d.hooks | Sort-Object)) {
    foreach ($g in @($d.hooks.$ev)) {
      if ($null -eq $g) { continue }
      $matcher = "$($g.matcher)"
      foreach ($h in @($g.hooks)) {
        if ($null -eq $h) { continue }
        $cmd = "$($h.command)"
        if (-not (Test-RouterText $cmd)) { $nOther++; continue }
        $nRouter++
        if ($evs -notcontains $ev) { $evs += $ev }
        $toks = @(Split-Cmd $cmd)
        # leading VAR=value words are not the interpreter (and they can hold a secret)
        while (($toks.Count -gt 0) -and ($toks[0] -match '^[A-Za-z_][A-Za-z0-9_]*=')) { $toks = @($toks | Select-Object -Skip 1) }
        $interp = ''
        if ($toks.Count -gt 0) { $interp = $toks[0] }
        $runhook = (($toks.Count -gt 1) -and ($toks[1] -eq 'run-hook'))
        $hf = ''
        foreach ($t in $toks) { if ($t -match '\.(py|sh)$') { $hf = $t } }
        $hfx = [System.Environment]::ExpandEnvironmentVariables($hf)
        $fOk = ($hfx -and (Test-Path -LiteralPath $hfx))
        $iOk = Test-CmdExists $interp
        $st = '-'; $pk = '-'
        if ($fOk) { $st = Get-HookStamp $hfx }
        $pdir = Get-PkgHooksDir $interp
        if ((-not $pdir) -and $RouterInterp) { $pdir = Get-PkgHooksDir $RouterInterp }
        if ($pdir -and $hf) {
          $base = (Split-Path -Leaf $hf) -replace '^llm[_-]router-', ''
          $src = Join-Path $pdir $base
          if (Test-Path -LiteralPath $src) { $pk = Get-HookStamp $src }
        }
        $verdict = '?'
        if (($st -ne '-') -and ($pk -ne '-')) { if ($st -eq $pk) { $verdict = 'same' } else { $verdict = 'STALE'; $stale++ } }
        if ((-not $fOk) -or (-not $iOk)) { $bad++ }
        $pfx = $interp + $(if ($runhook) { ' run-hook' } else { '' }) + ' ' + $(if ($hf) { (Split-Path -Parent $hf) + '\' } else { '' })
        if ($prefixes -notcontains $pfx) { $prefixes += $pfx }
        if (-not $HookInterp) { if ($interp -match '^[A-Za-z0-9_./:@~ \\-]{1,300}$') { $HookInterp = $interp } else { $HookInterp = '[CMD]' } }
        $mtxt = ''
        if ($matcher) { $mtxt = '[' + ([regex]::Replace($matcher, '[^A-Za-z0-9_|.*^$()-]', '?')) + ']' }
        $line = "  $(Get-NameOk $ev)$mtxt " + $(if ($hf) { Split-Path -Leaf $hf } else { '?' }) + " file=" + $(if ($fOk) { 'ok' } else { 'MISSING' }) + " interp=" + $(if ($iOk) { 'ok' } else { 'MISSING' }) + " stamp=$st pkg=$pk $verdict"
        if ($h.timeout) { $line += ' timeout=' + (Get-SafeVal $h.timeout) }
        Out-L $line
      }
    }
  }
  Out-L ("${sf}: llm-router hooks registered=$nRouter events=[" + ($evs -join ',') + "] broken(file or interpreter missing)=$bad stale_stamp=$stale other_hooks=$nOther")
  foreach ($p in @($prefixes | Select-Object -First 4)) { if ($p -match '^[A-Za-z0-9_./:@~ ${}%\\-]{1,400}$') { Out-L "  hook command prefix: $p" } else { Out-L '  hook command prefix: [CMD]' } }
  $script:Facts['hooks_registered'] = "$nRouter"; $script:Facts['hooks_broken'] = "$bad"; $script:Facts['hooks_stale'] = "$stale"
  Out-L ("${sf}: disableAllHooks=" + (Get-SafeVal $d.disableAllHooks) + ' (none = not set)')
  $script:Facts['user_disable_all_hooks'] = (Get-SafeVal $d.disableAllHooks)
  if ($d.statusLine) {
    if (Test-RouterText "$($d.statusLine.command)") { Out-L "${sf}: statusLine=llm-router"; $script:Facts['statusline'] = 'llm-router' } else { Out-L "${sf}: statusLine=other (not llm-router)"; $script:Facts['statusline'] = 'other' }
  } else { Out-L "${sf}: statusLine=none (llm-router skips it on Windows when bash is not on PATH)"; $script:Facts['statusline'] = 'none' }
  $msNames = Get-Props $d.mcpServers
  $hit = @($msNames | Where-Object { $RouterNames -contains $_ })
  Out-L ("${sf}: mcpServers=$($msNames.Count) server(s); llm_router entry=" + $(if ($hit.Count) { 'yes' } else { 'no' }))
  foreach ($k in $hit) { Show-Mcp $k $d.mcpServers.$k $sf }
  if ($d.env) {
    Out-L ("${sf}: env block NAMES: " + ((Get-EnvNames $d.env) -join ', '))
    if ($d.env.ANTHROPIC_BASE_URL) { $script:Facts['settings_base_url'] = (Get-UrlClass "$($d.env.ANTHROPIC_BASE_URL)") }
  } else { Out-L "${sf}: env block: none" }
  Out-L ("${sf}: apiKeyHelper=" + $(if ($d.apiKeyHelper) { 'configured' } else { 'none' }) + " forceLoginMethod=" + (Get-SafeVal $d.forceLoginMethod) + " model=" + (Get-SafeVal $d.model) + " permissions.defaultMode=" + (Get-SafeVal $d.permissions.defaultMode))
  if ($d.apiKeyHelper) { $script:Facts['api_key_helper'] = 'yes' }
  $hfc = @(Get-ChildItem -Path (Join-Path $sd 'hooks\llm_router-*.py') -ErrorAction SilentlyContinue).Count
  Out-L ("  $sd\hooks: $hfc llm_router-*.py file(s); rules\llm_router.md: " + $(if (Test-Path -LiteralPath (Join-Path $sd 'rules\llm_router.md')) { 'present' } else { 'absent' }))
}
Out-L "expected for llm-routing ${AuditedRouterVersion}: 15 hook registrations on 7 events (SessionStart, UserPromptSubmit, PreToolUse, SubagentStart, PostToolUse, Stop, SessionEnd)"
foreach ($f in $ClaudeJsons) {
  if (-not (Test-Path -LiteralPath $f)) { Out-L "${f}: absent"; continue }
  $j = $ClaudeJsonObjs[$f]
  if ($null -eq $j) { $script:Facts['config_unread'] = 'yes'; Out-L "  ${f}: present but not readable as JSON"; continue }
  $msNames = Get-Props $j.mcpServers
  $hit = @($msNames | Where-Object { $RouterNames -contains $_ })
  Out-L ("  ${f}: user-scope mcpServers=$($msNames.Count) server(s); llm_router entry=" + $(if ($hit.Count) { 'yes' } else { 'no' }))
  foreach ($k in $hit) { Show-Mcp $k $j.mcpServers.$k $f }
  $nScope = 0; $nDis = 0; $projNames = Get-Props $j.projects
  foreach ($pn in $projNames) {
    $pv = $j.projects.$pn
    if (@(Get-Props $pv.mcpServers | Where-Object { $RouterNames -contains $_ }).Count -gt 0) { $nScope++ }
    if (@(@($pv.disabledMcpServers) + @($pv.disabledMcpjsonServers) | Where-Object { $RouterNames -contains "$_" }).Count -gt 0) { $nDis++ }
  }
  Out-L "  ${f}: projects=$($projNames.Count) with a project-scope llm_router=$nScope with llm_router DISABLED=$nDis"
}
$cwdMcp = Join-Path (Get-Location).Path '.mcp.json'
foreach ($mf in @($cwdMcp, "$env:APPDATA\Claude\claude_desktop_config.json")) {
  if ($mf -and (Test-Path -LiteralPath $mf)) {
    # the current directory is not printed: it can name a project or a client
    $ml = $mf
    if ($mf -eq $cwdMcp) { $ml = '.\.mcp.json' }
    $j = Get-Json $mf
    if ($null -eq $j) { Out-L "  ${ml}: present but not readable as JSON"; continue }
    $msNames = Get-Props $j.mcpServers
    $hit = @($msNames | Where-Object { $RouterNames -contains $_ })
    Out-L ("  ${ml}: mcpServers=$($msNames.Count) server(s); llm_router entry=" + $(if ($hit.Count) { 'yes' } else { 'no' }))
    foreach ($k in $hit) { Show-Mcp $k $j.mcpServers.$k $ml }
  }
}
$McpCmd = $script:Facts['mcp_cmd']
$Same = 'unknown'
if ($RouterInterp -and $HookInterp) { if ((Split-Path -Parent $RouterInterp).ToLower() -eq (Split-Path -Parent $HookInterp).ToLower()) { $Same = 'yes' } else { $Same = 'NO (hooks use a different interpreter than the PATH command)' } }
if ($McpCmd -and $RouterCmd -and ($McpCmd -match '^[A-Za-z]:\\')) {
  if ((Split-Path -Parent $McpCmd).ToLower() -ne (Split-Path -Parent $RouterCmd).ToLower()) { $Same = "$Same; MCP command is in a different directory than the PATH command" }
}
Out-L ("same installation? PATH command runs on: " + $(if ($RouterInterp) { $RouterInterp } elseif ($RouterCmd) { $RouterCmd } else { 'none' }) + " | hooks run on: " + $(if ($HookInterp) { $HookInterp } else { 'none registered' }) + " | MCP server command: " + $(if ($McpCmd) { $McpCmd } else { 'none registered' }))
Out-L "  verdict: $Same"
$cx = "$UserHome\.codex\config.toml"
if ($env:CODEX_HOME) { $cx = Join-Path $env:CODEX_HOME 'config.toml' }
if (Test-Path -LiteralPath $cx) { Out-L ("codex config ${cx}: llm_router MCP entry: " + $(if (Select-String -LiteralPath $cx -Pattern '^\[mcp_servers\."?llm_router' -Quiet) { 'yes' } else { 'no' })) } else { Out-L "codex config ${cx}: absent" }

# ------------------------------------------------------------------------------------------- 8
Out-H '8 ENTERPRISE-MANAGED SETTINGS'
$ManagedAny = 'no'
$mdir = Join-Path $env:ProgramFiles 'ClaudeCode'
foreach ($f in @((Join-Path $mdir 'managed-settings.json'), (Join-Path $mdir 'managed-mcp.json'), (Join-Path $env:ProgramData 'ClaudeCode\managed-settings.json'), (Join-Path $env:ProgramData 'ClaudeCode\managed-mcp.json'))) {
  if (Test-Path -LiteralPath $f) { $ManagedAny = 'yes'; Show-Managed (Get-Json $f) $f } else { Out-L "  ${f}: absent" }
}
Out-L '  (C:\ProgramData\ClaudeCode is the legacy location; current Claude Code reads C:\Program Files\ClaudeCode)'
$dropin = Join-Path $mdir 'managed-settings.d'
if (Test-Path -LiteralPath $dropin) {
  $k = 0
  foreach ($x in @(Get-ChildItem -LiteralPath $dropin -Filter '*.json' -ErrorAction SilentlyContinue)) { $k++; if ($k -le 8) { $ManagedAny = 'yes'; Show-Managed (Get-Json $x.FullName) $x.FullName } }
  Out-L "  ${dropin}: $k file(s)"
} else { Out-L "  ${dropin}: absent" }
foreach ($rk in @('HKLM:\SOFTWARE\Policies\ClaudeCode', 'HKCU:\SOFTWARE\Policies\ClaudeCode')) {
  if (Test-Path -Path $rk) {
    $ManagedAny = 'yes'
    $val = $null
    try { $val = (Get-ItemProperty -Path $rk -Name 'Settings' -ErrorAction Stop).Settings } catch { $val = $null }
    if ($val) {
      $obj = $null
      try { $obj = ($val | ConvertFrom-Json -ErrorAction Stop) } catch { $obj = $null }
      Show-Managed $obj "registry $rk (Settings)"
    } else {
      $script:Facts['managed_unread'] = 'yes'
      Out-L ("  registry ${rk}: key PRESENT, no readable Settings value; value names: " + ((Get-Props (Get-ItemProperty -Path $rk) | Where-Object { $_ -notlike 'PS*' } | ForEach-Object { Get-NameOk $_ }) -join ', '))
    }
  } else { Out-L "  registry ${rk}: absent" }
}
if (Test-Path -LiteralPath (Join-Path $CcDir 'remote-settings.json')) { $ManagedAny = 'yes'; Show-Managed (Get-Json (Join-Path $CcDir 'remote-settings.json')) (Join-Path $CcDir 'remote-settings.json') }
Out-L 'note: server-managed settings (set in the claude.ai admin console) are fetched at login and may not be on disk; inside Claude Code, /status shows "Setting sources".'

# ------------------------------------------------------------------------------------------- 9
Out-H '9 ROUTER''S OWN NON-MUTATING COMMANDS'
Out-L 'not run by design: doctor (forbidden), status (writes classifier state), verify (HTTP call to Ollama), mode (can write a fail-open record).'
if (-not $RouterCmd) { Out-L 'llm-router is not on PATH: nothing to run.' }
elseif (($WrongPkg -eq 'yes') -and (-not $RightVer)) { Out-L 'the llm-router command belongs to the wrong package: nothing is run.' }
else {
  Out-L "llm-router --version: $RouterVersionLine"
  if ($RouterVersionLine -eq "llm-router v$AuditedRouterVersion") {
    $r = Invoke-Limited $RouterCmd 'install --check' 20
    if ($r.TimedOut) { Out-L '$ llm-router install --check  -> TIMED OUT after 20s (killed)' }
    else {
      Out-L ('$ llm-router install --check  [rc={0} {1:N2}s{2}]' -f $r.Rc, ($r.Ms / 1000.0), $(if ($r.Ms -ge 3000) { ' SLOW' } else { '' }))
      $k = 0
      foreach ($line in @($r.Out -split "`r?`n")) { if ($line.Trim() -ne '') { $k++; if ($k -le 45) { Out-L "  | $line" } } }
      if ($k -gt 45) { Out-L "  | ... ($k lines in total, first 45 shown)" }
    }
  } else { Out-L "install --check NOT run: only version $AuditedRouterVersion was read and proven read-only; this machine reports ""$RouterVersionLine""." }
}

# ------------------------------------------------------------------------------------------ 10
Out-H '10 LLM-ROUTER STATE DIR'
$stateExists = Test-Path -LiteralPath $StateDir
Out-L ("state dir: $StateDir (" + $(if ($env:LLM_ROUTER_HOME) { 'from LLM_ROUTER_HOME' } else { 'default' }) + "; exists=" + $(if ($stateExists) { 'yes' } else { 'no' }) + ")")
$EnvEnforce = ''; $YamlEnforce = ''
if ($stateExists) {
  $items = @(Get-ChildItem -LiteralPath $StateDir -Force -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending)
  Out-L "top-level entries: $($items.Count) (newest first; size in bytes). A name is printed only when it is a file name llm-router itself uses; any other name is counted, not printed."
  $shownN = 0; $otherF = 0; $otherD = 0
  foreach ($it in $items) {
    if ($StateNames -ccontains $it.Name) {
      $shownN++
      if ($shownN -gt 40) { continue }
      $sz = '-'
      if (-not $it.PSIsContainer) { $sz = "$($it.Length)" }
      Out-L ("  {0,11}  {1}  {2}{3}" -f $sz, $it.LastWriteTime.ToString('MMM dd HH:mm', [System.Globalization.CultureInfo]::InvariantCulture), $it.Name, $(if ($it.PSIsContainer) { '\' } else { '' }))
    } elseif ($it.PSIsContainer) { $otherD++ } else { $otherF++ }
  }
  if ($shownN -gt 40) { Out-L "  ... $shownN known names in total, first 40 shown" }
  if ($otherF -gt 0) { Out-L "  [other-file] x$otherF" }
  if ($otherD -gt 0) { Out-L "  [other-dir] x$otherD" }
  $envf = Join-Path $StateDir '.env'
  if (Test-Path -LiteralPath $envf) {
    $names = @()
    foreach ($line in @(Get-Content -LiteralPath $envf -ErrorAction SilentlyContinue)) {
      $m = [regex]::Match($line, '^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$')
      if (-not $m.Success) { continue }
      $k = $m.Groups[1].Value; $v = $m.Groups[2].Value.Trim().Trim('"').Trim("'")
      if (($Allow -contains $k) -and (-not (Test-NameDeny $k)) -and (Test-SafeVal $v)) { $names += "$k=$v" } else { $names += $k }
      if (($k -eq 'LLM_ROUTER_ENFORCE') -and (Test-SafeVal $v)) { $EnvEnforce = $v }
    }
    Out-L '.env variables (NAMES only; values shown only for allowlisted mode flags):'
    Out-L ('  ' + (($names | Select-Object -First 60) -join ', '))
    Out-L "  ($($names.Count) variable(s) in .env)"
  } else { Out-L '.env: absent' }
  $ry = Join-Path $StateDir 'routing.yaml'
  if (Test-Path -LiteralPath $ry) {
    $yamlSeen = $false
    foreach ($line in @(Get-Content -LiteralPath $ry -ErrorAction SilentlyContinue)) {
      $m = [regex]::Match($line, '^\s*enforce:\s*["'']?([^"''#\s]*)')
      if ($m.Success -and (-not $yamlSeen)) { $yamlSeen = $true; $YamlEnforce = $m.Groups[1].Value }
    }
    # only a known mode name is printed
    if (-not $yamlSeen -or (-not $YamlEnforce)) { $YamlEnforce = ''; Out-L 'routing.yaml enforce: not set' }
    elseif (@('smart','hard','soft','advise','suggest','shadow','off') -ccontains $YamlEnforce) { Out-L "routing.yaml enforce: $YamlEnforce" }
    else { $YamlEnforce = ''; Out-L 'routing.yaml enforce: set, but not a known mode name (value not printed)' }
  }
  $af = Join-Path $StateDir 'authority'
  if (Test-Path -LiteralPath $af) {
    $au = "$(Get-Content -LiteralPath $af -TotalCount 1 -ErrorAction SilentlyContinue)".Trim()
    if (@('route','advise') -contains $au) { Out-L "authority file: $au" } else { Out-L 'authority file: present, content not route/advise' }
  }
  if (Test-Path -LiteralPath (Join-Path $StateDir 'proxy_default.json')) { Out-L 'proxy_default.json: present (the per-call proxy may be set as ANTHROPIC_BASE_URL; see settings env block in section 7)' }
}
$envNames = @([System.Environment]::GetEnvironmentVariables().Keys | Where-Object { $_ -match '^(LLM_ROUTER_|ANTHROPIC_|CLAUDE_|CLAUDECODE|OPENAI_|GEMINI_|GOOGLE_|OLLAMA_|CODEX_|AWS_|PERPLEXITY|GROQ_|MISTRAL_|DEEPSEEK_|OPENROUTER_|XAI_|MOONSHOT_|KIMI_)' } | Sort-Object)
$shownNames = @()
foreach ($n in @($envNames | Select-Object -First 80)) {
  $st = Get-EnvState $n
  if ($st -like 'set =*') { $shownNames += ($n + $st.Substring(4)) } else { $shownNames += $n }
}
Out-L 'LLM_ROUTER_* / related variables in this shell (NAMES; values only for allowlisted mode flags):'
Out-L ('  ' + $(if ($shownNames.Count) { $shownNames -join ', ' } else { 'none' }))
$Enforce = 'smart (built-in default)'
if ($env:LLM_ROUTER_ENFORCE -and (Test-SafeVal $env:LLM_ROUTER_ENFORCE)) { $Enforce = "$($env:LLM_ROUTER_ENFORCE) (shell env)" }
elseif ($EnvEnforce) { $Enforce = "$EnvEnforce (state .env)" }
elseif ($YamlEnforce) { $Enforce = "$YamlEnforce (routing.yaml)" }
Out-L "effective enforce mode: $Enforce   [a repo .llm_router.yml or a per-session file can still override it]"
Out-L 'scheduled tasks (listed only; nothing is started, stopped or changed):'
try {
  $tasks = @(Get-ScheduledTask -ErrorAction Stop | Where-Object { ($_.TaskName -match 'llm.?router') -or ($_.TaskPath -match 'llm.?router') } | Select-Object -First 10)
  if ($tasks.Count) { foreach ($t in $tasks) { Out-L ("  " + $t.TaskPath + $t.TaskName + "  state=" + $t.State) } } else { Out-L '  none found' }
} catch { Out-L '  Task Scheduler could not be listed (Get-ScheduledTask not available or not permitted)' }

# ------------------------------------------------------------------------------------------ 11
Out-H '11 OPERATIONAL LOGS (metadata only; free text is withheld because it can carry prompt text)'
if ($stateExists) {
  $he = Join-Path $StateDir 'hook_errors.log'
  if (Test-Path -LiteralPath $he) {
    Out-L 'hook_errors.log: last 25 rows as metadata:'
    foreach ($line in @(Get-Content -LiteralPath $he -Tail 25 -ErrorAction SilentlyContinue)) {
      $row = $null
      try { $row = ($line | ConvertFrom-Json -ErrorAction Stop) } catch { $row = $null }
      if ($null -eq $row) { Out-L '  (unparsed row withheld)'; continue }
      $err = "$($row.error)"
      $cls = ''
      $m = [regex]::Match($err, '^[A-Za-z_.]+(Error|Exception|Expired|Warning|Exit)')
      if ($m.Success) { $cls = ' class=' + $m.Value }
      $mod = ''
      $m2 = [regex]::Match($err, 'No module named [''"]?([A-Za-z0-9_.]+)')
      if ($m2.Success) { $mod = ' module=' + (Get-OkMod $m2.Groups[1].Value) }
      Out-L ("  " + (Get-OkTs $row.timestamp) + " hook=" + (Get-OkName $row.hook) + " category=" + (Get-LogCategory $err) + $cls + $mod + " tool=" + (Get-OkTool $row.context.tool_name) + " task=" + (Get-OkName $row.context.task_type) + " error_len=" + $err.Length)
    }
  } else { Out-L 'hook_errors.log: absent' }
  $hl = Join-Path $StateDir 'hook_latency.jsonl'
  if (Test-Path -LiteralPath $hl) {
    $agg = @{}
    $total = 0
    foreach ($line in @(Get-Content -LiteralPath $hl -Tail 400 -ErrorAction SilentlyContinue)) {
      $row = $null
      try { $row = ($line | ConvertFrom-Json -ErrorAction Stop) } catch { $row = $null }
      if ($null -eq $row) { continue }
      $total++
      $hk = Get-OkName $row.hook
      if (-not $agg.ContainsKey($hk)) { $agg[$hk] = @{ n = 0; sum = 0.0; max = 0.0; slow = 0; to = 0 } }
      $ms = 0.0
      try { $ms = [double]$row.elapsed_ms } catch { $ms = 0.0 }
      $agg[$hk].n++; $agg[$hk].sum += $ms
      if ($ms -gt $agg[$hk].max) { $agg[$hk].max = $ms }
      if ($ms -gt 2000) { $agg[$hk].slow++ }
      if ($row.timed_out -eq $true) { $agg[$hk].to++ }
    }
    Out-L "hook_latency.jsonl summary (last $total rows):"
    foreach ($hk in ($agg.Keys | Sort-Object)) { $a = $agg[$hk]; Out-L ("  hook=$hk n=$($a.n) avg_ms=" + [int]($a.sum / [Math]::Max(1, $a.n)) + " max_ms=" + [int]$a.max + " over_2s=$($a.slow) timed_out=$($a.to)") }
  } else { Out-L 'hook_latency.jsonl: absent' }
  $fo = Join-Path $StateDir 'fail_open.jsonl'
  if (Test-Path -LiteralPath $fo) {
    $codes = @{}
    foreach ($line in @(Get-Content -LiteralPath $fo -Tail 500 -ErrorAction SilentlyContinue)) {
      $m = [regex]::Match($line, '"code":\s*"([^"]*)"')
      $c = '?'
      if ($m.Success) { $c = Get-OkName $m.Groups[1].Value }
      if ($codes.ContainsKey($c)) { $codes[$c]++ } else { $codes[$c] = 1 }
    }
    Out-L 'fail_open.jsonl: count by code in the last 500 rows:'
    foreach ($c in ($codes.Keys | Sort-Object { -$codes[$_] } | Select-Object -First 16)) { Out-L "  code=$c n=$($codes[$c])" }
  } else { Out-L 'fail_open.jsonl: absent' }
  $logs = @(Get-ChildItem -Path (Join-Path $StateDir '*.log'), (Join-Path $StateDir 'logs\*.log') -ErrorAction SilentlyContinue | Where-Object { $_.Name -ne 'hook_errors.log' } | Select-Object -First 6)
  $lk = 0
  foreach ($lf in $logs) {
    # a log file name is printed only when it is a name llm-router itself uses
    $lk++
    $ll = "[other-log #$lk]"
    if ($StateNames -ccontains $lf.Name) { $ll = $lf.Name }
    if ($lf.DirectoryName -and ((Split-Path -Leaf $lf.DirectoryName) -eq 'logs')) { $ll = "logs\$ll" }
    Out-L "${ll}: shape of the last 50 lines:"
    $shown = 0; $withheld = 0; $outLines = @()
    foreach ($line in @(Get-Content -LiteralPath $lf.FullName -Tail 50 -ErrorAction SilentlyContinue)) {
      $m = [regex]::Match($line, '^\s+File "([^"]*)", (line \d+)(, in [A-Za-z0-9_<>.]+)')
      if ($line -match '^Traceback') { $outLines += '  Traceback'; $shown++ }
      elseif ($m.Success) {
        # file name and function name only for the router package; other code can be private
        if ($m.Groups[1].Value -match '[\\/]llm_router[\\/]') { $outLines += ('  File ".../llm_router/.../' + ([regex]::Replace(($m.Groups[1].Value -replace '^.*[\\/]', ''), '[^A-Za-z0-9_.-]', '')) + '", ' + $m.Groups[2].Value + $m.Groups[3].Value) }
        else { $outLines += ('  File "[not llm_router]", ' + $m.Groups[2].Value) }
        $shown++
      }
      elseif ($line -match '^([A-Za-z_.]+(Error|Exception|Expired|Warning|Exit|Interrupt))') { $outLines += ('  ' + $Matches[1] + ' (category=' + (Get-LogCategory $line) + ', message withheld)'); $shown++ }
      elseif ($line -match '^\[?(\d{4}-\d{2}-\d{2}[T ][0-9:.,+Z-]+).*?(WARNING|WARN|ERROR|CRITICAL|FATAL)') { $outLines += ('  ' + $Matches[1] + ' ' + $Matches[2] + ' category=' + (Get-LogCategory $line) + ' (message withheld)'); $shown++ }
      else { $withheld++ }
    }
    foreach ($o in @($outLines | Select-Object -Last 8)) { Out-L $o }
    Out-L "  ($shown shape line(s) shown, $withheld free-text line(s) withheld)"
  }
  if ($logs.Count -eq 0) { Out-L 'other *.log files: none' }
  Out-L 'not printed on purpose: proxy_calls.jsonl, intercepts.jsonl, usage.db and other ledgers (they can hold prompt text).'
} else { Out-L 'no state dir: no logs.' }

# ------------------------------------------------------------------------------------------ 12
Out-H '12 OLLAMA'
# unknown until 'ollama list' really ran and ended with rc=0
$OllamaModels = 'unknown'
$ol = Get-AllCmd 'ollama'
$ohClass = Get-UrlClass ([Environment]::GetEnvironmentVariable('OLLAMA_HOST'))
if (($ol.Count -gt 0) -and ($ohClass -ne 'empty') -and (-not $ohClass.StartsWith('localhost:'))) {
  # 'ollama list' asks the Ollama server named by OLLAMA_HOST. Run it only when that is this machine.
  Out-L "ollama list NOT run: OLLAMA_HOST points to another machine ($ohClass), so the command would make a network request."
  $OllamaModels = 'unknown (remote OLLAMA_HOST, not checked)'
} elseif ($ol.Count -gt 0) {
  # 'ollama list' STARTS the Ollama app when no server answers. So it runs only when a server
  # process (ollama.exe) already exists. This is a read-only look at the process table.
  $srv = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -eq 'ollama' })
  if ($srv.Count -eq 0) {
    Out-L 'ollama list: not run (no Ollama process). The command would start the Ollama app.'
  } else {
    $r = Invoke-Limited $ol[0] 'list' 10
    if ($r.Err) { Out-L "ollama list: could not start ($($r.Err))" }
    elseif ($r.TimedOut) { Out-L '$ ollama list  -> TIMED OUT after 10s (killed)' }
    else {
      Out-L ('$ ollama list  [rc={0} {1:N2}s{2}]' -f $r.Rc, ($r.Ms / 1000.0), $(if ($r.Cut) { ' OUTPUT-CUT-AT-64KB' } else { '' }))
      # Only model rows are printed, and only a plain model name. A name with a registry host or
      # a namespace, and every other line of the output, is counted, not printed.
      $rows = 0; $plain = 0; $priv = 0; $other = 0; $k = 0
      foreach ($line in @($r.Out -split "`r?`n")) {
        if ($line.Trim() -eq '') { continue }
        $k++
        $f = @($line.Trim() -split '\s+')
        if (($k -eq 1) -and ($f[0] -ceq 'NAME')) { continue }
        if (($f.Count -ge 3) -and ($f[1] -cmatch '^[0-9a-f]{6,16}$')) {
          $rows++
          if ($f[0] -cmatch '^[a-z0-9][a-z0-9._-]{0,59}(:[A-Za-z0-9._-]{1,40})?$') { $plain++; if ($plain -le 25) { Out-L ("  | " + $f[0]) } } else { $priv++ }
        } else { $other++ }
      }
      if ($plain -gt 25) { Out-L "  | ... $plain plain model names in total, first 25 shown" }
      if ($priv -gt 0) { Out-L "  | [model with a registry host or namespace] x$priv" }
      if ($other -gt 0) { Out-L "  | [other output line] x$other (not printed)" }
      if ($r.Rc -eq 0) { $OllamaModels = "$rows" }
    }
  }
} else { Out-L 'ollama: not on PATH (no HTTP probe is made)'; $OllamaModels = 'n/a (ollama not on PATH)' }

# ------------------------------------------------------------------------------------------ 13
Out-H '13 SUMMARY'
$auth = @()
if ($env:CLAUDE_CODE_USE_BEDROCK) { $auth += 'bedrock' }
if ($env:CLAUDE_CODE_USE_VERTEX) { $auth += 'vertex' }
if ($env:CLAUDE_CODE_USE_FOUNDRY) { $auth += 'foundry' }
$bu = ''
if ($env:ANTHROPIC_BASE_URL) { $bu = Get-UrlClass $env:ANTHROPIC_BASE_URL } elseif ($script:Facts['settings_base_url']) { $bu = $script:Facts['settings_base_url'] }
if ($bu -like 'localhost:*') { $auth += "base_url=$bu" } elseif ($bu -and ($bu -ne 'api.anthropic.com')) { $auth += 'custom-gateway' }
if ($env:ANTHROPIC_API_KEY) { $auth += 'api_key_env' }
if ($env:ANTHROPIC_AUTH_TOKEN) { $auth += 'auth_token_env' }
if ($env:CLAUDE_CODE_OAUTH_TOKEN) { $auth += 'oauth_token_env' }
if ($script:Facts['api_key_helper'] -eq 'yes') { $auth += 'apiKeyHelper' }
if ($script:Facts['primary_api_key'] -eq 'yes') { $auth += 'console_api_key_stored' }
if ($script:Facts['oauth_file'] -eq 'yes') { $auth += ('oauth_file(' + $script:Facts['subscription_type'] + ')') } elseif ($script:Facts['oauth_account'] -eq 'yes') { $auth += 'oauth_account_in_claude_json' }
if ($auth.Count -eq 0) { $auth += 'none-detected' }
function Get-Fact([string]$k, [string]$default) { if ($script:Facts.ContainsKey($k) -and $script:Facts[$k]) { return $script:Facts[$k] } return $default }
Out-L "diag_version: $LrdVersion (ps1)"
Out-L 'os: windows'
Out-L ("python_ok: " + $(if ($RouterCmd) { $PythonOk } else { 'n/a (llm-router not on PATH)' }))
Out-L "any_python_ge_311_on_path: $Py311Any"
Out-L ("router_on_path: " + $(if ($RouterCmd) { 'yes' } else { 'no' }))
Out-L "install_method: $InstallMethod"
Out-L ("version: " + $(if ($RightVer) { $RightVer } elseif ($RouterVersionLine) { $RouterVersionLine } else { 'not found' }))
Out-L "wrong_package: $WrongPkg"
Out-L "n_installs: $NInst"
Out-L "same_install_path_hooks_mcp: $Same"
Out-L ("claude_present: " + $(if ($ClaudeVer) { 'yes' } else { 'no' }))
Out-L ("claude_config_dir_mismatch: " + $(if ($CcDir -ne $RtClaudeDir) { 'yes' } else { 'no' }))
# A count or a "no" is printed only when the files were really read. Otherwise: unknown.
$cfgUnread = ((Get-Fact 'config_unread' 'no') -eq 'yes')
$hrDefault = '0'
if ($SettingsSeen) { $hrDefault = 'unknown (settings.json exists but could not be read)' }
$mrDefault = 'no'
if ($cfgUnread) { $mrDefault = 'unknown (a config file could not be read)' }
$polDefault = 'no'
if ((Get-Fact 'managed_unread' 'no') -eq 'yes') { $polDefault = 'unknown (a managed settings source exists but could not be read)' }
Out-L ("hooks_registered: " + (Get-Fact 'hooks_registered' $hrDefault))
Out-L ("hooks_broken: " + (Get-Fact 'hooks_broken' 'n/a'))
Out-L ("hooks_stale: " + (Get-Fact 'hooks_stale' 'n/a'))
Out-L ("mcp_registered: " + (Get-Fact 'mcp_registered' $mrDefault))
Out-L ("mcp_command_exists: " + (Get-Fact 'mcp_cmd_exists' 'n/a'))
Out-L ("statusline: " + (Get-Fact 'statusline' 'n/a'))
Out-L "managed_settings_present: $ManagedAny"
Out-L ("hooks_disabled_by_policy: " + (Get-Fact 'hooks_disabled_by_policy' $polDefault))
Out-L ("hooks_disabled_by_user_setting: " + (Get-Fact 'user_disable_all_hooks' 'n/a'))
Out-L ("mcp_blocked_by_policy: " + (Get-Fact 'mcp_blocked_by_policy' $polDefault))
Out-L "proxy_set: $ProxySet"
Out-L ("system_proxy_set: " + (Get-Fact 'system_proxy' 'no'))
Out-L "no_proxy_covers_localhost: $NpLocal"
Out-L ("auth_type: " + ($auth -join ' '))
Out-L "ollama_present: $OllamaPresent"
Out-L "ollama_models: $OllamaModels"
Out-L "codex_present: $CodexPresent"
Out-L "enforce_mode: $Enforce"
Out-L ("state_dir_exists: " + $(if ($stateExists) { 'yes' } else { 'no' }))
Out-L 'json_parser: powershell'
Out-L $LrdFileHint
$n = $script:Lines.Count
$script:Lines.Add("== END == lines=$($n + 1) complete=yes")
$script:Lines | ForEach-Object { Write-Output $_ }
