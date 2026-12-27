# Terrain Forge - brug tussen de browser en Blender
# Serveert de projectmap op http://127.0.0.1:8765/ en start Blender op de achtergrond voor renders.
# Luistert alleen op 127.0.0.1 (alleen deze computer).
param([int]$Port = 8765)

$Root     = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Renders  = Join-Path $Root 'renders'
$Cache    = Join-Path $Root 'cache'
$ScriptPy = Join-Path $Root 'blender\render_scene.py'
New-Item -ItemType Directory -Force -Path $Renders, $Cache | Out-Null
$jobs = @{}

function Find-Blender {
  $cfg = Join-Path $Root 'bridge\config.json'
  if (Test-Path $cfg) {
    try { $c = Get-Content $cfg -Raw | ConvertFrom-Json; if ($c.blenderPath -and (Test-Path $c.blenderPath)) { return $c.blenderPath } } catch {}
  }
  $bases = @("$env:ProgramFiles\Blender Foundation", "${env:ProgramFiles(x86)}\Blender Foundation", "$env:LOCALAPPDATA\Programs\Blender Foundation")
  $found = @()
  foreach ($b in $bases) { if (Test-Path $b) { $found += Get-ChildItem $b -Recurse -Depth 2 -Filter blender.exe -ErrorAction SilentlyContinue } }
  $steam = "${env:ProgramFiles(x86)}\Steam\steamapps\common\Blender\blender.exe"
  if (Test-Path $steam) { $found += Get-Item $steam }
  if ($found.Count -gt 0) { return ($found | Sort-Object { $_.Directory.Name } -Descending | Select-Object -First 1).FullName }
  $cmd = Get-Command blender.exe -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  return $null
}

function Send-Bytes($ctx, [byte[]]$bytes, $type, [int]$code = 200) {
  $ctx.Response.StatusCode = $code
  $ctx.Response.ContentType = $type
  $ctx.Response.Headers.Add('Cache-Control', 'no-store')
  $ctx.Response.ContentLength64 = $bytes.Length
  $ctx.Response.OutputStream.Write($bytes, 0, $bytes.Length)
}
function Send-Json($ctx, $obj, [int]$code = 200) {
  Send-Bytes $ctx ([Text.Encoding]::UTF8.GetBytes(($obj | ConvertTo-Json -Depth 6 -Compress))) 'application/json; charset=utf-8' $code
}
function Save-Body($ctx, $path) {
  $fs = [IO.File]::Create($path)
  try { $ctx.Request.InputStream.CopyTo($fs) } finally { $fs.Close() }
}
function Read-Shared($path) {
  if (-not (Test-Path $path)) { return '' }
  $fs = [IO.File]::Open($path, 'Open', 'Read', 'ReadWrite')
  try { $sr = New-Object IO.StreamReader($fs); return $sr.ReadToEnd() } finally { $fs.Close() }
}
function Job-Dir($id) {
  if ($id -notmatch '^\d{8}_\d{6}$') { return $null }
  $d = Join-Path $Renders $id
  if (Test-Path $d) { return $d } else { return $null }
}

$types = @{ '.html'='text/html; charset=utf-8'; '.js'='text/javascript'; '.css'='text/css'; '.png'='image/png';
            '.jpg'='image/jpeg'; '.json'='application/json'; '.glb'='model/gltf-binary'; '.blend'='application/octet-stream'; '.txt'='text/plain; charset=utf-8' }

$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://127.0.0.1:$Port/")
$listener.Start()
$bl = Find-Blender
Write-Host "Terrain Forge draait op http://127.0.0.1:$Port/"
if ($bl) { Write-Host "Blender gevonden: $bl" } else { Write-Host "Blender NIET gevonden - installeer Blender of zet het pad in bridge\config.json" }
Write-Host "Sluit dit venster om te stoppen."

while ($listener.IsListening) {
  $ctx = $listener.GetContext()
  $req = $ctx.Request
  $path = [Uri]::UnescapeDataString($req.Url.AbsolutePath)
  try {
    if ($path -eq '/api/config') {
      $b = Find-Blender
      Send-Json $ctx @{ blender = $b; ok = [bool]$b }
    }
    elseif ($path -eq '/api/upload' -and $req.HttpMethod -eq 'POST') {
      $name = $req.QueryString['name']
      if ($name -notmatch '^[a-zA-Z0-9_.-]+$') { Send-Json $ctx @{ error = 'ongeldige naam' } 400 }
      else { Save-Body $ctx (Join-Path $Cache $name); Send-Json $ctx @{ ok = $true } }
    }
    elseif ($path -eq '/api/render' -and $req.HttpMethod -eq 'POST') {
      $blender = Find-Blender
      if (-not $blender) { Send-Json $ctx @{ error = 'Blender niet gevonden. Installeer Blender of zet het pad in bridge\config.json.' } 500 }
      else {
        $id = Get-Date -Format 'yyyyMMdd_HHmmss'
        $dir = Join-Path $Renders $id
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        Save-Body $ctx (Join-Path $dir 'scene.json')
        $argLine = "-b --factory-startup -P `"$ScriptPy`" -- `"$dir`""
        $p = Start-Process -FilePath $blender -ArgumentList $argLine -WindowStyle Hidden -PassThru `
               -RedirectStandardOutput (Join-Path $dir 'log.txt') -RedirectStandardError (Join-Path $dir 'err.txt')
        $jobs[$id] = $p
        Write-Host "Render gestart: $id"
        Send-Json $ctx @{ id = $id }
      }
    }
    elseif ($path -eq '/api/status') {
      $id = $req.QueryString['id']; $dir = Job-Dir $id
      if (-not $dir) { Send-Json $ctx @{ error = 'onbekende render' } 404 }
      else {
        $r = @{ id = $id; done = (Test-Path (Join-Path $dir 'result.png')); stage = ''; pct = 0; sample = 0; samples = 0; running = $false; error = $null }
        $pj = Join-Path $dir 'progress.json'
        if (Test-Path $pj) { try { $pr = (Read-Shared $pj) | ConvertFrom-Json; $r.stage = $pr.stage; $r.pct = $pr.pct } catch {} }
        $log = Read-Shared (Join-Path $dir 'log.txt')
        $m = [regex]::Matches($log, 'Sample (\d+)/(\d+)')
        if ($m.Count -gt 0) { $last = $m[$m.Count - 1]; $r.sample = [int]$last.Groups[1].Value; $r.samples = [int]$last.Groups[2].Value }
        $p = $jobs[$id]
        if ($p) { $r.running = -not $p.HasExited }
        if (-not $r.done -and $p -and $p.HasExited) {
          $errTxt = Join-Path $dir 'error.txt'
          if (Test-Path $errTxt) { $r.error = Read-Shared $errTxt }
          else { $r.error = (((Read-Shared (Join-Path $dir 'err.txt')) + "`n" + $log) -split "`n" | Select-Object -Last 15) -join "`n" }
        }
        Send-Json $ctx $r
      }
    }
    elseif ($path -eq '/api/open') {
      $dir = Job-Dir $req.QueryString['id']
      if ($dir) { Start-Process explorer.exe $dir; Send-Json $ctx @{ ok = $true } } else { Send-Json $ctx @{ error = 'onbekend' } 404 }
    }
    else {
      $rel = $path.TrimStart('/'); if ($rel -eq '') { $rel = 'index.html' }
      $full = [IO.Path]::GetFullPath((Join-Path $Root $rel))
      if ($full.StartsWith($Root) -and (Test-Path $full -PathType Leaf)) {
        $ext = [IO.Path]::GetExtension($full).ToLower()
        $t = $types[$ext]; if (-not $t) { $t = 'application/octet-stream' }
        if ($req.HttpMethod -eq 'HEAD') { $ctx.Response.StatusCode = 200; $ctx.Response.ContentType = $t }
        else { Send-Bytes $ctx ([IO.File]::ReadAllBytes($full)) $t }
      } else { $ctx.Response.StatusCode = 404 }
    }
  } catch {
    Write-Host "Fout: $_"
    try { Send-Json $ctx @{ error = "$_" } 500 } catch {}
  }
  try { $ctx.Response.Close() } catch {}
}
