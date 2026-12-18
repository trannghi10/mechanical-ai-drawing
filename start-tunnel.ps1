# CAD Studio Tunnel - Tu dong chon phuong thuc ket noi toi uu (Tailscale Funnel / Ngrok / Cloudflare)
$ErrorActionPreference = "Continue"
Set-Location -LiteralPath $PSScriptRoot

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

# Lay dia chi IP mang noi bo (LAN/Wifi)
$localIP = ""
try {
    $localIP = (Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias "Wi-Fi*","Ethernet*","vEthernet*" -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notmatch "^(127\.|169\.254\.)" } |
        Select-Object -ExpandProperty IPAddress -First 1)
} catch {}
if (-not $localIP) { $localIP = "127.0.0.1" }

# 1. Kiem tra va tu dong bat Backend CAD Studio neu chua chay
$backendRunning = $false
try {
    $tcp = New-Object System.Net.Sockets.TcpClient
    $iar = $tcp.BeginConnect("127.0.0.1", 8765, $null, $null)
    $success = $iar.AsyncWaitHandle.WaitOne(800)
    if ($success) { $backendRunning = $true }
    $tcp.Close()
} catch {}

if (-not $backendRunning) {
    Write-Host ""
    Write-Host "==========================================================================" -ForegroundColor Cyan
    Write-Host " [1/2] Dang tu dong khoi dong May chu CAD Studio (Backend tai port 8765)..." -ForegroundColor Yellow
    Write-Host "==========================================================================" -ForegroundColor Cyan
    
    $pyCmd = "python"
    $localPy = Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"
    if (Test-Path $localPy) { $pyCmd = $localPy }

    $runBat = Join-Path $PSScriptRoot "run.bat"
    if (Test-Path $runBat) {
        Start-Process -FilePath "cmd.exe" -ArgumentList "/c `"$runBat`"" -WindowStyle Minimized
    } else {
        Start-Process -FilePath $pyCmd -ArgumentList "-m uvicorn backend.main:app --host 0.0.0.0 --port 8765 --proxy-headers --forwarded-allow-ips=*" -WindowStyle Minimized
    }

    # Cho den khi Backend san sang (toi da 15 giay)
    $waitCount = 0
    while ($waitCount -lt 15) {
        Start-Sleep -Seconds 1
        $waitCount++
        try {
            $tcp = New-Object System.Net.Sockets.TcpClient
            $iar = $tcp.BeginConnect("127.0.0.1", 8765, $null, $null)
            if ($iar.AsyncWaitHandle.WaitOne(500)) {
                $backendRunning = $true
                $tcp.Close()
                break
            }
            $tcp.Close()
        } catch {}
    }
}

if ($backendRunning) {
    Write-Host " [OK] Backend CAD Studio da san sang tai port 8765." -ForegroundColor Green
} else {
    Write-Host " [CANH BAO] Khong the ket noi Backend 8765. Tunnel van se tiep tuc mo." -ForegroundColor DarkYellow
}

# 2. Tim kiem Tailscale tren he thong
$tailscaleCmd = ""
if (Get-Command tailscale -ErrorAction SilentlyContinue) {
    $tailscaleCmd = "tailscale"
} else {
    $tsPaths = @(
        "C:\Program Files\Tailscale\tailscale.exe",
        "C:\Program Files (x86)\Tailscale\tailscale.exe",
        "$env:LOCALAPPDATA\Tailscale\tailscale.exe",
        "$env:LOCALAPPDATA\Programs\Tailscale\tailscale.exe"
    )
    foreach ($p in $tsPaths) {
        if (Test-Path $p) {
            $tailscaleCmd = $p
            break
        }
    }
}

# Kiem tra trang thai Tailscale neu co
$tailscaleReady = $false
$tailscaleDns = ""
if ($tailscaleCmd) {
    try {
        $tsStatus = & $tailscaleCmd status --json 2>$null | ConvertFrom-Json
        if ($tsStatus -and $tsStatus.BackendState -eq "Running" -and $tsStatus.Self.DNSName) {
            $tailscaleReady = $true
            $tailscaleDns = $tsStatus.Self.DNSName.TrimEnd('.')
        }
    } catch {}
}

# ==============================================================================
# PHUONG AN 1: TAILSCALE FUNNEL (UU TIEN HANG DAU - MIEN PHI, CO DINH, BAO MAT)
# ==============================================================================
if ($tailscaleReady -and $tailscaleDns) {
    $tunnelUrl = "https://$tailscaleDns/"
    
    # Kich hoat Funnel tren port 8765 (Background de khong bi crash neu mat focus)
    & $tailscaleCmd funnel --bg 8765 *>$null

    Clear-Host
    Write-Host ""
    Write-Host "==========================================================================" -ForegroundColor Green
    Write-Host "     DUONG LINK TRUY CAP CAD STUDIO DA SAN SANG! (TAILSCALE FUNNEL)       " -ForegroundColor Yellow
    Write-Host "==========================================================================" -ForegroundColor Green
    Write-Host ""
    Write-Host " [1] LINK TRUY CAP INTERNET TOAN CAU (CO DINH VINH VIEN):" -ForegroundColor White
    Write-Host "     ->  $tunnelUrl" -ForegroundColor Cyan
    Write-Host "     * DA TU DONG COPY VAO CLIPBOARD! (Chi can Ctrl + V gui cho moi nguoi)" -ForegroundColor Green
    Write-Host "     * Link nay KHONG BAO GIO BI DOI khi khoi dong lai." -ForegroundColor Gray
    Write-Host ""
    Write-Host " [2] LINK TRUY CAP TRONG CUNG WIFI / LAN (SIEU TOC):" -ForegroundColor White
    Write-Host "     ->  http://$($localIP):8765/" -ForegroundColor Yellow
    Write-Host "     * May tinh, dien thoai hoac may tinh bang chung Wifi truy cap cuc nhanh." -ForegroundColor Gray
    Write-Host ""
    Write-Host "--------------------------------------------------------------------------" -ForegroundColor DarkGray
    Write-Host " * PHIM TAT NHANH:" -ForegroundColor White
    Write-Host "     [O] - Mo link trong trinh duyet" -ForegroundColor Gray
    Write-Host "     [C] - Copy lai link vao Clipboard" -ForegroundColor Gray
    Write-Host "     [Q] - Tat Tunnel va Thoat" -ForegroundColor Gray
    Write-Host " * LUU Y: Ban co the thu nho (minimize) cua so nay xuong taskbar." -ForegroundColor DarkYellow
    Write-Host "==========================================================================" -ForegroundColor Green
    Write-Host ""

    # Tu dong copy link vao clipboard
    try { Set-Clipboard -Value $tunnelUrl } catch {}

    # Ghi file DUONG-LINK-HIEN-TAI.txt
    try {
        $txtPath = Join-Path $PSScriptRoot "DUONG-LINK-HIEN-TAI.txt"
        $linkInfo = @"
==========================================================================
             DUONG LINK TRUY CAP CAD STUDIO DANG HOAT DONG
==========================================================================

[1] LINK INTERNET (CO DINH VINH VIEN, GUI CHO NGUOI O XA):
$tunnelUrl

[2] LINK CUNG MANG WIFI (CO DINH, SIEU TOC):
http://$($localIP):8765/

* Giai phap: Tailscale Funnel (HTTPS, Bao mat, Mien phi 100%)
* Link nay da duoc copy san vao Clipboard cua ban.
* Ban chi can bam Ctrl + V de gui qua Zalo/Facebook hoac dan vao trinh duyet.
==========================================================================
"@
        [System.IO.File]::WriteAllText($txtPath, $linkInfo, [System.Text.Encoding]::UTF8)
    } catch {}

    # Vong lap giam sat va ho tro phim tat
    $running = $true
    while ($running) {
        if ([Console]::KeyAvailable) {
            $key = [Console]::ReadKey($true).Key
            if ($key -eq [System.ConsoleKey]::Q) {
                Write-Host "`n Dang tat Tailscale Funnel..." -ForegroundColor Yellow
                & $tailscaleCmd funnel reset *>$null
                Write-Host " Da tat Funnel thanh cong. Tam biet!" -ForegroundColor Green
                Start-Sleep -Seconds 1
                $running = $false
                break
            } elseif ($key -eq [System.ConsoleKey]::O) {
                Write-Host " Dang mo trinh duyet..." -ForegroundColor Cyan
                Start-Process $tunnelUrl
            } elseif ($key -eq [System.ConsoleKey]::C) {
                try {
                    Set-Clipboard -Value $tunnelUrl
                    Write-Host " Da copy lai link vao Clipboard!" -ForegroundColor Green
                } catch {}
            }
        }
        Start-Sleep -Milliseconds 500
    }
    exit 0
}

# ==============================================================================
# PHUONG AN 2: NGROK (NEU DA CAU HINH TRONG storage\ngrok.env)
# ==============================================================================
$envFile = Join-Path $PSScriptRoot "storage\ngrok.env"
$authToken = ""
$staticDomain = ""
if (Test-Path $envFile) {
    $lines = Get-Content $envFile -ErrorAction SilentlyContinue
    foreach ($l in $lines) {
        if ($l -match "^\s*NGROK_AUTHTOKEN\s*=\s*(\S+)") { $authToken = $matches[1].Trim() }
        if ($l -match "^\s*NGROK_DOMAIN\s*=\s*(\S+)") { $staticDomain = $matches[1].Trim() }
    }
}
if ($authToken -and $staticDomain) {
    & "$PSScriptRoot\start-tunnel-ngrok.ps1"
    exit
}

# ==============================================================================
# PHUONG AN 3: CLOUDFLARE QUICK TUNNEL (DU PHONG KHI CHUA CO TAILSCALE/NGROK)
# ==============================================================================
$cloudflaredCmd = ""
if (Get-Command cloudflared -ErrorAction SilentlyContinue) {
    $cloudflaredCmd = "cloudflared"
}

if (-not $cloudflaredCmd) {
    $rootFiles = @(
        (Join-Path $PSScriptRoot "cloudflared.exe"),
        (Join-Path $PSScriptRoot "cloudflared-windows-amd64.exe")
    )
    foreach ($rf in $rootFiles) {
        if ((Test-Path $rf) -and ((Get-Item $rf).Length -gt 10MB)) {
            $cloudflaredCmd = $rf
            break
        }
    }
}

if (-not $cloudflaredCmd) {
    $downloadsDir = Join-Path $env:USERPROFILE "Downloads"
    if (Test-Path $downloadsDir) {
        $foundInDownloads = Get-ChildItem -Path $downloadsDir -Filter "cloudflared*.exe" -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Length -gt 10MB } |
            Sort-Object LastWriteTime -Descending |
            Select-Object -First 1

        if ($foundInDownloads) {
            $cloudflaredCmd = $foundInDownloads.FullName
        }
    }
}

$toolsDir = Join-Path $PSScriptRoot "storage\tools"
$toolsExe = Join-Path $toolsDir "cloudflared.exe"
if (-not $cloudflaredCmd) {
    if ((Test-Path $toolsExe) -and ((Get-Item $toolsExe).Length -gt 10MB)) {
        $cloudflaredCmd = $toolsExe
    }
}

if (-not $cloudflaredCmd) {
    Write-Host "===================================================" -ForegroundColor Cyan
    Write-Host "  Dang tai cloudflared.exe tu Cloudflare ve may... " -ForegroundColor Yellow
    Write-Host "===================================================" -ForegroundColor Cyan
    $downloadUrl = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    try {
        if (-not (Test-Path $toolsDir)) { New-Item -ItemType Directory -Path $toolsDir -Force | Out-Null }
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
        $targetDl = Join-Path $PSScriptRoot "cloudflared.exe"
        Invoke-WebRequest -Uri $downloadUrl -OutFile $targetDl -UseBasicParsing
        if ((Test-Path $targetDl) -and ((Get-Item $targetDl).Length -gt 10MB)) {
            $cloudflaredCmd = $targetDl
        }
    } catch {}
}

if (-not $cloudflaredCmd) {
    Write-Host ""
    Write-Host "[CHU Y] Chua tim thay Tailscale va khong tai duoc cloudflared.exe!" -ForegroundColor Red
    pause
    exit 1
}

Write-Host "===================================================" -ForegroundColor Cyan
Write-Host "  DANG KHOI TAO DUONG LINK CONG KHAI CLOUDFLARE... " -ForegroundColor Yellow
Write-Host "  Dia chi mang noi bo (LAN) : http://$($localIP):8765/" -ForegroundColor Gray
Write-Host "  Vui long doi trong 3-5 giay de lay link...        " -ForegroundColor Gray
Write-Host "===================================================`n" -ForegroundColor Cyan

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $cloudflaredCmd
$psi.Arguments = "tunnel --url http://127.0.0.1:8765 --protocol http2"
$psi.UseShellExecute = $false
$psi.RedirectStandardError = $true
$psi.RedirectStandardOutput = $false
$psi.CreateNoWindow = $false

$proc = [System.Diagnostics.Process]::Start($psi)
$urlFound = $false

while (-not $proc.HasExited) {
    $line = $proc.StandardError.ReadLine()
    if ($null -eq $line) {
        Start-Sleep -Milliseconds 100
        continue
    }

    if (-not $urlFound -and $line -match "(https://[a-zA-Z0-9-]+\.trycloudflare\.com)" -and $matches[1] -notmatch "api\.trycloudflare\.com") {
        $urlFound = $true
        $tunnelUrl = $matches[1]

        Clear-Host
        Write-Host ""
        Write-Host "==========================================================================" -ForegroundColor Green
        Write-Host "             DUONG LINK TRUY CAP CAD STUDIO DA SAN SANG!                  " -ForegroundColor Yellow
        Write-Host "==========================================================================" -ForegroundColor Green
        Write-Host ""
        Write-Host " [1] LINK TRUY CAP QUA INTERNET (GUI CHO NGUOI O XA):" -ForegroundColor White
        Write-Host "     ->  $tunnelUrl" -ForegroundColor Cyan
        Write-Host "     * DA TU DONG COPY VAO CLIPBOARD! (Chi can Ctrl + V vao Zalo/Chat)" -ForegroundColor Green
        Write-Host ""
        Write-Host " [2] LINK TRUY CAP TRONG CUNG WIFI / NOI BO (CO DINH VA NHANH NHAT):" -ForegroundColor White
        Write-Host "     ->  http://$($localIP):8765/" -ForegroundColor Yellow
        Write-Host ""
        Write-Host "--------------------------------------------------------------------------" -ForegroundColor DarkGray
        Write-Host " * TRANG THAI : DANG HOAT DONG ON DINH (San sang cho nguoi khac truy cap)" -ForegroundColor Green
        Write-Host " * LUU Y     : GIU NGUYEN CUA SO NAY. Khi nao muon tat link thi dong cua so." -ForegroundColor DarkYellow
        Write-Host "==========================================================================" -ForegroundColor Green
        Write-Host ""

        try { Set-Clipboard -Value $tunnelUrl } catch {}
        try {
            $txtPath = Join-Path $PSScriptRoot "DUONG-LINK-HIEN-TAI.txt"
            $linkInfo = @"
==========================================================================
             DUONG LINK TRUY CAP CAD STUDIO DANG HOAT DONG
==========================================================================

[1] LINK INTERNET (GUI CHO NGUOI O XA):
$tunnelUrl

[2] LINK CUNG MANG WIFI (CO DINH, SIEU NHANH):
http://$($localIP):8765/

* Link nay da duoc copy san vao may tinh cua ban.
* Chi can bam Ctrl + V de gui qua Zalo hoac dan vao trinh duyet.
* Giu nguyen cua so start-tunnel dang chay de duy tri ket noi.
==========================================================================
"@
            [System.IO.File]::WriteAllText($txtPath, $linkInfo, [System.Text.Encoding]::UTF8)
        } catch {}
        try { Start-Process $tunnelUrl } catch {}
    }
}

$proc.WaitForExit()
