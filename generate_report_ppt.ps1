param(
  [Parameter(Mandatory=$true)][string]$TemplatePath,
  [Parameter(Mandatory=$true)][string]$JsonPath,
  [Parameter(Mandatory=$true)][string]$OutputPath
)

$ErrorActionPreference = "Stop"

function RGB([int]$r,[int]$g,[int]$b) {
  return $r + 256*$g + 65536*$b
}

$C_TEXT = RGB 31 41 55
$C_BLUE = RGB 35 56 125
$C_BLUE2 = RGB 0 59 112
$C_SUB = RGB 102 102 102
$C_LINE = RGB 217 222 230
$C_LIGHT = RGB 245 247 250
$C_GOOD = RGB 6 118 71
$C_BAD = RGB 180 35 24
$C_WHITE = RGB 255 255 255

function Set-TextStyle($shape, [string]$fontName, [double]$fontSize, [bool]$bold, [int]$color, [int]$align=1) {
  $tr = $shape.TextFrame.TextRange
  $tr.Font.Name = $fontName
  $tr.Font.Size = $fontSize
  $tr.Font.Bold = $(if($bold){-1}else{0})
  $tr.Font.Color.RGB = $color
  $tr.ParagraphFormat.Alignment = $align
}

function Add-Text($slide,[double]$l,[double]$t,[double]$w,[double]$h,[string]$text,[double]$size=11,[bool]$bold=$false,[int]$color=0,[int]$align=1) {
  $shape=$slide.Shapes.AddTextbox(1,$l,$t,$w,$h)
  $shape.TextFrame.TextRange.Text=$text
  $shape.TextFrame.MarginLeft=2
  $shape.TextFrame.MarginRight=2
  $shape.TextFrame.MarginTop=1
  $shape.TextFrame.MarginBottom=1
  $shape.TextFrame.WordWrap=-1
  if($color -eq 0){$color=$C_TEXT}
  Set-TextStyle $shape "Malgun Gothic" $size $bold $color $align
  return $shape
}

function Add-BaseSlide($pres,[string]$title,[string]$pageText) {
  $slide=$pres.Slides.Add($pres.Slides.Count+1,12)
  Add-Text $slide 39 12 520 28 $title 17 $true $C_TEXT 1 | Out-Null
  Add-Text $slide 820 1 105 13 "Smart input device  Business" 7.5 $false $C_BLUE 1 | Out-Null
  Add-Text $slide 47 518 110 13 $pageText 8 $false $C_SUB 1 | Out-Null
  Add-Text $slide 765 518 150 13 "SAMJIN Confidential" 8 $false $C_SUB 3 | Out-Null
  return $slide
}

function Add-Card($slide,[double]$l,[double]$t,[double]$w,[double]$h,[string]$label,[string]$value,[int]$valueColor=0) {
  $shape=$slide.Shapes.AddShape(5,$l,$t,$w,$h)
  $shape.Fill.ForeColor.RGB=$C_LIGHT
  $shape.Line.ForeColor.RGB=$C_LINE
  $shape.Line.Weight=0.8
  Add-Text $slide ($l+10) ($t+8) ($w-20) 16 $label 8.5 $false $C_SUB 1 | Out-Null
  if($valueColor -eq 0){$valueColor=$C_TEXT}
  Add-Text $slide ($l+10) ($t+28) ($w-20) 28 $value 20 $true $valueColor 1 | Out-Null
}

function Set-Cell($cell,[string]$text,[double]$size=9,[bool]$bold=$false,[int]$fontColor=0,[int]$fillColor=0,[int]$align=1) {
  $cell.Shape.TextFrame.TextRange.Text=$text
  $cell.Shape.TextFrame.MarginLeft=3
  $cell.Shape.TextFrame.MarginRight=3
  $cell.Shape.TextFrame.MarginTop=2
  $cell.Shape.TextFrame.MarginBottom=2
  if($fontColor -eq 0){$fontColor=$C_TEXT}
  $cell.Shape.TextFrame.TextRange.Font.Name="Malgun Gothic"
  $cell.Shape.TextFrame.TextRange.Font.Size=$size
  $cell.Shape.TextFrame.TextRange.Font.Bold=$(if($bold){-1}else{0})
  $cell.Shape.TextFrame.TextRange.Font.Color.RGB=$fontColor
  $cell.Shape.TextFrame.TextRange.ParagraphFormat.Alignment=$align
  if($fillColor -ne 0){
    $cell.Shape.Fill.ForeColor.RGB=$fillColor
    $cell.Shape.Fill.Solid()
  }
}

function PctText($v) {
  if($null -eq $v){ return "N/A" }
  $n=[double]$v
  return ("{0:N1}%" -f $n)
}

function DurationText([double]$seconds) {
  if($seconds -le 0){ return "-" }
  $sec=[int][Math]::Round($seconds)
  $h=[Math]::Floor($sec/3600)
  $m=[Math]::Floor(($sec%3600)/60)
  $s=$sec%60
  if($h -gt 0){ return "$h h $m min" }
  if($m -gt 0){ return "$m min $s sec" }
  return "$s sec"
}

$data = Get-Content -LiteralPath $JsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
$reportTitle = if ($data.meta.title) { [string]$data.meta.title } else { "SmartThings 재실 센서 모니터" }
$ppt = $null
$pres = $null

try {
  $ppt = New-Object -ComObject PowerPoint.Application

  # PowerPoint COM does not allow Application.Visible = 0.
  # Keep the application visible as required by COM, then minimize its window.
  $ppt.Visible = -1
  $pres = $ppt.Presentations.Open($TemplatePath,$false,$false,$false)
  try { $ppt.WindowState = 2 } catch {}

  # Keep the original cover slide/master/theme only.
  for($i=$pres.Slides.Count; $i -ge 2; $i--){
    $pres.Slides.Item($i).Delete()
  }

  # ----- Cover -----
  $cover=$pres.Slides.Item(1)
  foreach($shape in $cover.Shapes){
    try{
      if($shape.HasTextFrame -and $shape.TextFrame.HasText){
        $txt=$shape.TextFrame.TextRange.Text
        if($txt -like "*Presence Sensor HW설계 검토*"){
          $shape.TextFrame.TextRange.Text="${reportTitle}`r오탐 / Report Count 분석"
          Set-TextStyle $shape "Malgun Gothic" 24 $true $C_TEXT 2
        } elseif($txt -like "*2026-11-05*"){
          $shape.TextFrame.TextRange.Text=($data.meta.generatedDate+"`r"+$data.meta.location+" / "+$data.meta.room)
          Set-TextStyle $shape "Malgun Gothic" 14 $false $C_SUB 2
        }
      }
    } catch {}
  }

  # ----- Slide 2 : Summary -----
  $s=Add-BaseSlide $pres "${reportTitle} : Summary" "Page 2"
  Add-Text $s 50 52 860 22 ("현재 : "+$data.meta.currentStart+" ~ "+$data.meta.currentEnd+
    "   |   비교 : "+$data.meta.previousStart+" ~ "+$data.meta.previousEnd+
    "   |   기준 : "+$data.meta.comparisonRule) 9.5 $false $C_SUB 1 | Out-Null

  $red=$data.summary.reductionPct
  $redColor=$C_TEXT
  if($null -ne $red){
    if([double]$red -gt 0){$redColor=$C_GOOD}
    elseif([double]$red -lt 0){$redColor=$C_BAD}
  }

  Add-Card $s 50 86 205 72 "현재 Total Report" ([string]$data.summary.currentTotal) $C_TEXT
  Add-Card $s 270 86 205 72 "직전 동일기간 Total" ([string]$data.summary.previousTotal) $C_TEXT
  Add-Card $s 490 86 205 72 "Report 감소율" (PctText $data.summary.reductionPct) $redColor
  Add-Card $s 710 86 200 72 "오탐 Episode" ([string]$data.summary.falseEpisodes) $(if([int]$data.summary.falseEpisodes -gt 0){$C_BAD}else{$C_GOOD})

  Add-Text $s 50 176 420 20 ("무인시간 : "+$data.idle.idleStart+" ~ "+$data.idle.idleEnd) 10 $true $C_TEXT 1 | Out-Null
  Add-Text $s 490 176 420 20 ("오탐 Present "+$data.summary.falsePresent+"건 / 오탐 Device "+
    $data.summary.falseDevices+"/"+$data.summary.deviceCount+" / Present 대비 "+$data.summary.falseSharePct+"%") 10 $true $(if([int]$data.summary.falsePresent -gt 0){$C_BAD}else{$C_GOOD}) 1 | Out-Null

  $caps=@($data.capabilities)
  $tbl=$s.Shapes.AddTable($caps.Count+1,5,50,210,860,245).Table
  $headers=@("구분","현재 기간","직전 동일기간","증감","감소율 %")
  for($c=1;$c -le 5;$c++){
    Set-Cell $tbl.Cell(1,$c) $headers[$c-1] 9.5 $true $C_WHITE $C_BLUE 2
  }
  for($r=0;$r -lt $caps.Count;$r++){
    $row=$r+2
    $x=$caps[$r]
    $fill=$(if($r%2 -eq 0){$C_WHITE}else{$C_LIGHT})
    Set-Cell $tbl.Cell($row,1) ([string]$x.item) 9 $false $C_TEXT $fill 1
    Set-Cell $tbl.Cell($row,2) ([string]$x.current) 9 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,3) ([string]$x.previous) 9 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,4) ([string]$x.delta) 9 $false $C_TEXT $fill 2
    $pc=$(if($null -eq $x.reductionPct){$C_SUB}elseif([double]$x.reductionPct -gt 0){$C_GOOD}elseif([double]$x.reductionPct -lt 0){$C_BAD}else{$C_TEXT})
    Set-Cell $tbl.Cell($row,5) (PctText $x.reductionPct) 9 $true $pc $fill 2
  }

  # ----- Slide 3 : Device comparison -----
  $s=Add-BaseSlide $pres "Device별 Report Count 비교 / 감소율" "Page 3"
  Add-Text $s 50 52 860 20 "현재 조회기간 vs 직전 동일기간 · 감소율(+) = Report 횟수 감소" 9.5 $false $C_SUB 1 | Out-Null

  $devs=@($data.devices)
  $maxRows=[Math]::Min($devs.Count,14)
  $tbl=$s.Shapes.AddTable($maxRows+1,8,35,82,890,390).Table
  $headers=@("Device","현재 Total","이전 Total","감소율 %","조도","온도/습도","Present","오탐(P/E)")
  for($c=1;$c -le 8;$c++){
    Set-Cell $tbl.Cell(1,$c) $headers[$c-1] 8.5 $true $C_WHITE $C_BLUE 2
  }

  for($r=0;$r -lt $maxRows;$r++){
    $row=$r+2
    $x=$devs[$r]
    $fill=$(if($r%2 -eq 0){$C_WHITE}else{$C_LIGHT})
    Set-Cell $tbl.Cell($row,1) ([string]$x.device) 8.3 $false $C_TEXT $fill 1
    Set-Cell $tbl.Cell($row,2) ([string]$x.currentTotal) 8.3 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,3) ([string]$x.previousTotal) 8.3 $false $C_TEXT $fill 2
    $pc=$(if($null -eq $x.reductionPct){$C_SUB}elseif([double]$x.reductionPct -gt 0){$C_GOOD}elseif([double]$x.reductionPct -lt 0){$C_BAD}else{$C_TEXT})
    Set-Cell $tbl.Cell($row,4) (PctText $x.reductionPct) 8.3 $true $pc $fill 2
    Set-Cell $tbl.Cell($row,5) ([string]$x.illuminance) 8.3 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,6) (($x.temperature.ToString())+"/"+($x.humidity.ToString())) 8.3 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,7) ([string]$x.present) 8.3 $false $C_TEXT $fill 2
    $falseText=([string]$x.falsePresent)+"/"+([string]$x.falseEpisodes)
    $fc=$(if([int]$x.falsePresent -gt 0){$C_BAD}else{$C_GOOD})
    Set-Cell $tbl.Cell($row,8) $falseText 8.3 $true $fc $fill 2
  }
  Add-Text $s 42 485 875 18 "오탐(P/E) = 무인시간 내 Present Event / 오탐 Episode" 8.5 $false $C_SUB 1 | Out-Null

  # ----- Slide 4 : False alarm analysis -----
  $s=Add-BaseSlide $pres "무인시간 오탐지 분석" "Page 4"
  Add-Text $s 50 52 860 20 ("무인시간 : "+$data.idle.idleStart+" ~ "+$data.idle.idleEnd+
      "   |   판정 : Present / motion active 발생") 9.5 $false $C_SUB 1 | Out-Null

  Add-Card $s 50 82 205 72 "오탐 Present" ([string]$data.summary.falsePresent) $(if([int]$data.summary.falsePresent -gt 0){$C_BAD}else{$C_GOOD})
  Add-Card $s 270 82 205 72 "오탐 Episode" ([string]$data.summary.falseEpisodes) $(if([int]$data.summary.falseEpisodes -gt 0){$C_BAD}else{$C_GOOD})
  Add-Card $s 490 82 205 72 "오탐 Device" (($data.summary.falseDevices.ToString())+"/"+($data.summary.deviceCount.ToString())) $(if([int]$data.summary.falseDevices -gt 0){$C_BAD}else{$C_GOOD})
  Add-Card $s 710 82 200 72 "Present 대비 오탐" (($data.summary.falseSharePct.ToString())+"%") $(if([double]$data.summary.falseSharePct -gt 0){$C_BAD}else{$C_GOOD})

  $idleDevs=@($data.idle.devices)
  $maxIdleRows=[Math]::Min($idleDevs.Count,12)
  $tbl=$s.Shapes.AddTable($maxIdleRows+1,7,35,180,890,300).Table
  $headers=@("Device","오탐 Present","Episode","최초 오탐","마지막 오탐","최대 유지","판정")
  for($c=1;$c -le 7;$c++){
    Set-Cell $tbl.Cell(1,$c) $headers[$c-1] 8.4 $true $C_WHITE $C_BLUE 2
  }
  for($r=0;$r -lt $maxIdleRows;$r++){
    $row=$r+2
    $x=$idleDevs[$r]
    $fill=$(if($r%2 -eq 0){$C_WHITE}else{$C_LIGHT})
    Set-Cell $tbl.Cell($row,1) ([string]$x.device) 8.1 $false $C_TEXT $fill 1
    Set-Cell $tbl.Cell($row,2) ([string]$x.presentEvents) 8.1 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,3) ([string]$x.episodes) 8.1 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,4) $(if([string]::IsNullOrEmpty([string]$x.firstFalse)){"-"}else{[string]$x.firstFalse}) 7.7 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,5) $(if([string]::IsNullOrEmpty([string]$x.lastFalse)){"-"}else{[string]$x.lastFalse}) 7.7 $false $C_TEXT $fill 2
    Set-Cell $tbl.Cell($row,6) (DurationText ([double]$x.maxEpisodeSeconds)) 8.1 $false $C_TEXT $fill 2
    $vc=$(if([string]$x.verdict -eq "오탐"){$C_BAD}else{$C_GOOD})
    Set-Cell $tbl.Cell($row,7) ([string]$x.verdict) 8.1 $true $vc $fill 2
  }

  # ----- Slide 5 : Conclusion -----
  $s=Add-BaseSlide $pres "내부 검토 요약" "Page 5"
  Add-Text $s 50 54 860 20 "Report 횟수 / 감소율 / 무인시간 오탐을 기준으로 현재 상태를 요약" 9.5 $false $C_SUB 1 | Out-Null

  $summaryRows = @()
  $summaryRows += [PSCustomObject]@{
    Item="Report Count"
    Result=("현재 "+$data.summary.currentTotal+" / 이전 "+$data.summary.previousTotal+" / 감소율 "+(PctText $data.summary.reductionPct))
    Judgment=$(if($null -eq $data.summary.reductionPct){"비교 필요"}elseif([double]$data.summary.reductionPct -gt 0){"감소"}elseif([double]$data.summary.reductionPct -lt 0){"증가"}else{"동일"})
  }
  $summaryRows += [PSCustomObject]@{
    Item="무인시간 오탐"
    Result=("Present "+$data.summary.falsePresent+"건 / Episode "+$data.summary.falseEpisodes+"회 / Device "+$data.summary.falseDevices+"대")
    Judgment=$(if([int]$data.summary.falsePresent -gt 0){"오탐 확인"}else{"오탐 없음"})
  }
  if($null -ne $data.summary.mostReduced){
    $summaryRows += [PSCustomObject]@{
      Item="Report 감소 최대 Device"
      Result=([string]$data.summary.mostReduced.device+" / "+(PctText $data.summary.mostReduced.reductionPct))
      Judgment="감소 기여"
    }
  }
  if($null -ne $data.summary.mostIncreased){
    $summaryRows += [PSCustomObject]@{
      Item="Report 증가 Device"
      Result=([string]$data.summary.mostIncreased.device+" / "+(PctText $data.summary.mostIncreased.reductionPct))
      Judgment=$(if([double]$data.summary.mostIncreased.reductionPct -lt 0){"증가 확인"}else{"특이 없음"})
    }
  }

  $tbl=$s.Shapes.AddTable($summaryRows.Count+1,3,60,100,840,250).Table
  $headers=@("검토 항목","결과","판단")
  for($c=1;$c -le 3;$c++){
    Set-Cell $tbl.Cell(1,$c) $headers[$c-1] 10 $true $C_WHITE $C_BLUE 2
  }
  for($r=0;$r -lt $summaryRows.Count;$r++){
    $row=$r+2
    $x=$summaryRows[$r]
    $fill=$(if($r%2 -eq 0){$C_WHITE}else{$C_LIGHT})
    Set-Cell $tbl.Cell($row,1) ([string]$x.Item) 9.3 $true $C_TEXT $fill 1
    Set-Cell $tbl.Cell($row,2) ([string]$x.Result) 9.3 $false $C_TEXT $fill 1
    $jc=$(if(([string]$x.Judgment -like "*오탐*") -or ([string]$x.Judgment -like "*증가 확인*")){$C_BAD}elseif(([string]$x.Judgment -like "*감소*") -or ([string]$x.Judgment -like "*없음*")){$C_GOOD}else{$C_TEXT})
    Set-Cell $tbl.Cell($row,3) ([string]$x.Judgment) 9.3 $true $jc $fill 2
  }

  Add-Text $s 60 380 840 54 ("※ 감소율(%) = (직전 동일기간 Report - 현재 Report) / 직전 동일기간 Report × 100`r"+
    "※ 오탐지는 입력한 마지막 실제 퇴실 ~ 최초 실제 입실 사이의 Present / motion active 기준") 9 $false $C_SUB 1 | Out-Null

  # Save output as Open XML PPTX.
  $pres.SaveAs($OutputPath,24)
}
finally {
  if($pres -ne $null){
    try{$pres.Close()}catch{}
  }
  if($ppt -ne $null){
    try{$ppt.Quit()}catch{}
  }
  [System.GC]::Collect()
  [System.GC]::WaitForPendingFinalizers()
}
