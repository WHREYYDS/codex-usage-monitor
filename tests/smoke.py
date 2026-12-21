"""Only run in packaging/verify.sh with a new private HOME, offline."""
import json,sys,os,time,http.client,socket,subprocess
from datetime import datetime,timezone
from pathlib import Path
from PySide6.QtCore import QObject,QTimer
from PySide6.QtQml import QQmlExpression,QQmlEngine
root=Path("/package")
sys.path.insert(0,str(root/"usr/lib/codex-usage-monitor-desktop"))
import desktop_app as app
home=Path.home()
assert not home.exists()
home.mkdir(mode=0o700)
fake=home/".codex/sessions"
fake.mkdir(parents=True)
runtime=Path(os.environ["XDG_RUNTIME_DIR"]);runtime.mkdir(mode=0o700)
ctx={};errors=[]
timestamp=datetime.now(timezone.utc).isoformat()
tokens={"input_tokens":80,"cached_input_tokens":20,"output_tokens":12,"total_tokens":92}
def row(t,p):return json.dumps({"timestamp":timestamp,"type":t,"payload":p})+"\n"
def usage(id):
    return row("token_usage_record",dict(thread_id="synthetic",turn_id="t1",response_id=id,usage=tokens))
log=fake/"synthetic.jsonl"
log.write_text(row("session_meta",dict(id="synthetic",timestamp=timestamp,model_provider="demo"))+row("turn_context",dict(turn_id="t1",model="demo"))+usage("r1")+row("event_msg",{"type":"token_count","rate_limits":{"primary":{"used_percent":23},"secondary":{"used_percent":41}}}))
class ProbeServer(app.Server):
    def __init__(self,addr,service,token):
        super().__init__(addr,service,token)
        ctx.update(port=self.server_port,token=token,service=service)
        assert addr[0]=="127.0.0.1"
class ProbeEngine(app.QQmlApplicationEngine):
    def load(self,*args):
        super().load(*args)
        if not self.rootObjects():raise AssertionError("No root QML window")
        ctx["main"]=self.rootObjects()[0]
        QTimer.singleShot(500,check)
def req(path,auth=True,**headers):
    conn=http.client.HTTPConnection("127.0.0.1",ctx["port"],timeout=3)
    try:
        if auth:headers["Authorization"]="Bearer "+ctx["token"]
        conn.request("GET","/api/v1/"+path,headers=headers)
        r=conn.getresponse()
        return r.status,json.loads(r.read())
    finally:conn.close()
def check():
    try:
        win=ctx["main"]
        view=win.findChild(QObject,"usageWebView")
        assert win.findChild(QObject,"compactUsage") is None
        assert win.findChild(QObject,"compactToggle") is None
        assert len(app.QGuiApplication.topLevelWindows())==1
        assert view is not None
        if time.monotonic()-start>24:
            raise AssertionError(("render timeout",view.property("title"),ctx.get("uiText"),ctx["service"].collector.status))
        if view.property("title")!="Codex 用量监控":
            QTimer.singleShot(100,check);return
        # Read only our own offline packaged test page through QML. No Codex/browser process is accessed.
        stage=ctx.get("stage",0)
        wanted=[("范围总 Token","92"),("主窗口已用","23%"),("本地采集","0.2.4")]
        if stage<len(wanted):
            if not all(v in ctx.get("uiText","") for v in wanted[stage]):
                action=["", "document.querySelector('[data-tab=account]').click();", "document.querySelector('#settings').click();"][stage]
                if stage==2 and ctx.get("clicked",0)>=2:
                    action="Array.from(document.querySelectorAll('button')).find(b=>b.innerText.includes('本地账本与采集状态'))?.click();"
                if stage and not (stage==2 and ctx.get("clicked")==2) and ctx.get("clicked",0)>=stage: action=""
                if action:ctx["clicked"]=ctx.get("clicked",0)+1
                js=action+"document.querySelector('#results').innerText+' / '+document.querySelector('#notice').innerText"
                expr="runJavaScript("+json.dumps(js)+",0,function(t){objectName='test-result:'+t})"
                ctx["expr"]=QQmlExpression(QQmlEngine.contextForObject(view),view,expr)
                ctx["expr"].evaluate()
                assert not ctx["expr"].hasError(),ctx["expr"].error().toString()
                def got():
                    t=view.objectName()
                    if t.startswith("test-result:"):ctx["uiText"]=t[len("test-result:"):]
                    view.setObjectName("usageWebView")
                    check()
                QTimer.singleShot(200,got)
                return
            ctx["stage"]=stage+1
            QTimer.singleShot(100,check);return
        assert win.property("viewError")==""
        assert req("compact",False)[0]==401 and req("compact",Origin="https://example.invalid")[0]==403
        assert req("compact",Host="example.invalid")[0]==403
        code,s=req("compact")
        assert code==200 and s["tokens"]==92 and s["responses"]==1 and s["secondary_used_pct"]==41
        assert set(s)=={"tokens","responses","quota_observed_at","primary_used_pct","secondary_used_pct"}
        for url in ("usage","dashboard?all_time=true","speed/throughput?scope=turn","routing","projects","health","storage","pricing/status"):
            code,_=req(url);assert code==200,(url,code)
        for url in ("events?thread_id=synthetic","account","external/status","routing/status","threads/synthetic/live"):
            assert req(url)[0]==404,url
        with log.open("a") as f:f.write(usage("r2"))
        ctx["service"].collector.request_scan()
        QTimer.singleShot(150,check_again)
    except BaseException as e:errors.append(e);app.QGuiApplication.instance().quit()
def check_again():
    try:
        qt=app.QGuiApplication.instance()
        if time.monotonic()-start>35:raise AssertionError("second aggregate not displayed")
        code,s=req("compact")
        if (code,s.get("tokens"))!=(200,184):
            QTimer.singleShot(100,check_again);return
        assert ctx["main"].isVisible()
        other=subprocess.Popen([str(root/"usr/bin/codex-usage-monitor-desktop")],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        until=time.monotonic()+5
        while other.poll() is None and time.monotonic()<until:
            qt.processEvents();time.sleep(.03)
        if other.poll() is None:other.terminate()
        _,stderr=other.communicate(timeout=5);assert other.returncode==0,stderr.decode()[:250]
        print("PASS desktop WebEngine; one main window, no floating window; 92→184 ledger update, 23%/41%; dashboard rendered numeric totals; second launch reused instance; HTTP 401/403/200 and unsupported routes 404",flush=True)
        ctx["main"].close()
    except BaseException as e:errors.append(e);app.QGuiApplication.instance().quit()
app.Server=ProbeServer;app.QQmlApplicationEngine=ProbeEngine
sys.argv=[sys.argv[0]]
start=time.monotonic()
assert app.main()==0
if errors:raise errors[0]
assert not list(runtime.rglob("focus-*"))
try:socket.create_connection(("127.0.0.1",ctx["port"]),timeout=1).close()
except ConnectionRefusedError:pass
else:raise AssertionError("still listening")
assert list(fake.parent.iterdir())==[fake]
# Start a fresh process through the exact executable in the .desktop menu entry,
# using the same isolated test home and distro libraries. Graceful SIGTERM is handled
# by the running Qt event loop and removes its private focus socket.
menu=(root/"usr/share/applications/codex-usage-monitor-desktop.desktop").read_text()
launcher=next(x.removeprefix("Exec=") for x in menu.splitlines() if x.startswith("Exec="))
assert launcher=="/usr/bin/codex-usage-monitor-desktop"
with subprocess.Popen([str(root/launcher.lstrip("/"))],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE) as launched:
    try:
        until=time.monotonic()+8
        while launched.poll() is None and time.monotonic()<until and not list(runtime.rglob("focus-*")):
            time.sleep(.03)
        assert launched.poll() is None and list(runtime.rglob("focus-*"))
        time.sleep(.8)
        assert launched.poll() is None
    finally:
        launched.terminate()
        _,err=launched.communicate(timeout=5)
    assert launched.returncode==0, (launched.returncode,err.decode()[:300])
assert not list(runtime.rglob("focus-*"))
print("PASS .desktop Exec: fresh process starts and shuts down gracefully.")
print("PASS shutdown; private launcher removed; account and session configurations untouched.")

