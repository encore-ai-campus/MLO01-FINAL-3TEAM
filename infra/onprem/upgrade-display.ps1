# One-time update of the pre-existing, version-pinned kiosk launcher.
$ErrorActionPreference = 'Stop'
$base=Join-Path $env:LOCALAPPDATA 'VIP-Grafana'
$p=Join-Path $base 'display.cjs'
if((Get-FileHash $p).Hash -ne '7F16C17DA1853D995C460AD6C50232642C6799C928E2119F876DBEE55AFD0F8D'){throw 'unknown version'}
$src=[IO.File]::ReadAllText($p)
$prev="start().catch(async()=>{status('error',{phase});if(session)await session.close().catch(()=>{});process.exitCode=1});"
if(!$src.Contains($prev)){throw 'unexpected source'}
$next=@'
async function launchWithRetry(){
  for(let n=0;n<10;n++){
    try {
      closed=false;
      needsLoad=true;
      first=true;
      await start();
      return;
    } catch(error) {
      const code=/timeout/i.test(error.message)?'timeout':/closed/i.test(error.message)?'closed':/lock|in use/i.test(error.message)?'profile-busy':'startup';
      status('retry',{phase,attempt:n+1,code});
      if(session)await session.close().catch(()=>{});
      session=null;
      await wait(15000);
    }
  }
  status('error',{phase});process.exitCode=1;
}
launchWithRetry();
'@
[IO.File]::WriteAllText("$base\display-next.cjs",$src.Replace($prev,$next),[Text.UTF8Encoding]::new($false))
& "$env:ProgramFiles\nodejs\node.exe" --check "$base\display-next.cjs"
if($LASTEXITCODE -ne 0){throw 'syntax'}
[IO.File]::Replace("$base\display-next.cjs",$p,"$base\display-original.cjs")
