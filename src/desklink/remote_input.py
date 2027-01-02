"""Browser Touchpad & Keyboard HTTP server (port 8765), platform-agnostic."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import threading

from desklink.backends.base import PlatformBackend

log = logging.getLogger("desklink.remote_input")

TOUCHPAD_HTML = """<!doctype html>
<html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>DeskLink Touchpad</title>
<style>
*{box-sizing:border-box;-webkit-user-select:none;user-select:none;touch-action:none}
html,body{margin:0;padding:6px;background:#141820;color:#e6edf3;font-family:system-ui,-apple-system,sans-serif;height:100%;overflow:hidden;display:flex;flex-direction:column;gap:6px}
#pad{flex:1;min-height:150px;background:radial-gradient(circle at 50% 45%,#222a38,#181e29);border:1px solid #303b4f;border-radius:12px;display:flex;align-items:center;justify-content:center;color:#6c7b95;font-size:13px;text-align:center;position:relative}
.row{display:flex;gap:5px}
button{flex:1;background:#232c3d;color:#e6edf3;border:1px solid #334057;border-radius:8px;padding:8px 4px;font-size:12px;font-weight:600;cursor:pointer}
button:active{background:#344461}
.kb{display:flex;gap:5px}
input{flex:1;background:#1d2432;color:#fff;border:1px solid #334057;border-radius:8px;padding:8px 10px;font-size:14px;-webkit-user-select:text;user-select:text;touch-action:auto;outline:none}
.send{flex:0 0 auto;padding:8px 14px;background:#1f6f43;border-color:#2c8f58}
</style></head><body>
<div id="pad">Touchpad<br><span style="font-size:11px;opacity:.7">1 palec: ruch / klik · 2×stuk+trzymaj: przeciągnij · 2 palce: scroll / PPM</span></div>
<div class="row">
  <button onclick="api('/click',{btn:'left'})">LPM</button>
  <button id="dragBtn" onclick="toggleDrag()">Przeciągnij</button>
  <button onclick="api('/click',{btn:'right'})">PPM</button>
  <button onclick="api('/scroll',{delta:240})">▲</button>
  <button onclick="api('/scroll',{delta:-240})">▼</button>
</div>
<div class="kb">
  <input id="txt" type="text" placeholder="Wpisz tekst na komputerze..." autocomplete="off">
  <button class="send" onclick="sendTxt()">Wyślij</button>
</div>
<div class="row" data-wl-keys="2">
  <button onclick="api('/key',{key:'back'})">← Wstecz</button>
  <button onclick="api('/key',{key:'space'})" style="flex:1.5">Spacja</button>
  <button onclick="api('/key',{key:'enter'})">Enter ↵</button>
  <button onclick="api('/key',{key:'backspace'})">⌫</button>
</div>
<div class="row">
  <button onclick="api('/key',{key:'esc'})">Esc</button>
  <button onclick="api('/key',{key:'win'})">Win</button>
  <button onclick="api('/key',{key:'alttab'})">Alt+Tab</button>
  <button onclick="api('/key',{key:'ctrltab'})">Ctrl+Tab</button>
  <button onclick="api('/key',{key:'ctrl'})">Ctrl</button>
</div>
<script>
function api(p,b){fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}).catch(()=>{})}
const txt=document.getElementById('txt');
const dragBtn=document.getElementById('dragBtn');
let dragLock=false,tapDrag=false,pendingSecond=false,clickTimer=null,holdTimer=null;
window.__wlNativeTapDrag=true;
function setDragUI(on){dragBtn.style.background=on?'#d97706':'';dragBtn.style.borderColor=on?'#f59e0b':'';dragBtn.textContent=on?'Upuść':'Przeciągnij';if(typeof pad!=='undefined'&&pad){pad.style.borderColor=on?'#f59e0b':'#303b4f';pad.style.boxShadow=on?'inset 0 0 18px rgba(245,158,11,0.28)':'';}}
function startTapDrag(){if(tapDrag)return;pendingSecond=false;if(holdTimer){clearTimeout(holdTimer);holdTimer=null;}tapDrag=true;api('/mouse_down',{btn:'left'});setDragUI(true);if(navigator.vibrate)navigator.vibrate(18);}
function toggleDrag(){dragLock=!dragLock;api(dragLock?'/mouse_down':'/mouse_up',{btn:'left'});setDragUI(dragLock);}
function sendTxt(){if(!txt.value)return;api('/type',{text:txt.value});txt.value='';}
txt.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();if(txt.value){sendTxt();}else{api('/key',{key:'enter'});}}});
const pad=document.getElementById('pad');
let pts=new Map(),last=null,moved=0,startT=0,maxF=0,accX=0,accY=0,accS=0,flushing=false;
function flush(){
  flushing=false;
  const dx=Math.trunc(accX),dy=Math.trunc(accY),ds=Math.trunc(accS);
  accX-=dx;accY-=dy;accS-=ds;
  if(dx||dy)api('/move',{dx,dy});
  if(ds)api('/scroll',{delta:ds});
}
function sched(){if(!flushing){flushing=true;requestAnimationFrame(flush);}}
pad.addEventListener('pointerdown',e=>{
  pad.setPointerCapture(e.pointerId);
  pts.set(e.pointerId,{x:e.clientX,y:e.clientY});
  if(pts.size===1){
    moved=0;startT=Date.now();maxF=1;last={x:e.clientX,y:e.clientY};
    if(!dragLock && clickTimer){
      clearTimeout(clickTimer);clickTimer=null;
      pendingSecond=true;
      holdTimer=setTimeout(()=>{if(pendingSecond&&pts.size===1)startTapDrag();},160);
    }
  }else{
    if(pendingSecond){pendingSecond=false;if(holdTimer){clearTimeout(holdTimer);holdTimer=null;}}
    maxF=Math.max(maxF,pts.size);last=avg();
  }
});
pad.addEventListener('pointermove',e=>{
  if(!pts.has(e.pointerId))return;
  pts.set(e.pointerId,{x:e.clientX,y:e.clientY});
  const cur=avg();
  if(last){
    const dx=cur.x-last.x,dy=cur.y-last.y;
    moved+=Math.hypot(dx,dy);
    if(pendingSecond && moved>6)startTapDrag();
    if(pts.size===1){const spd=Math.min(3.0,1.35+Math.hypot(dx,dy)*0.04);accX+=dx*spd;accY+=dy*spd;sched();}
    else if(pts.size>=2){accS-=dy*6;sched();}
  }
  last=cur;
});
function endPtr(e){
  pts.delete(e.pointerId);
  if(pts.size===0){
    const dt=Date.now()-startT;
    if(holdTimer){clearTimeout(holdTimer);holdTimer=null;}
    if(tapDrag){
      tapDrag=false;api('/mouse_up',{btn:'left'});setDragUI(dragLock);
    }else if(pendingSecond){
      pendingSecond=false;
      api('/click',{btn:'left'});
      setTimeout(()=>api('/click',{btn:'left'}),35);
    }else if(moved<22&&dt<340){
      if(dragLock){dragLock=false;api('/mouse_up',{btn:'left'});setDragUI(false);}
      else if(maxF>=2){api('/click',{btn:'right'});}
      else{clickTimer=setTimeout(()=>{clickTimer=null;api('/click',{btn:'left'});},240);}
    }
    last=null;maxF=0;
  }else{last=avg();}
}
pad.addEventListener('pointerup',endPtr);pad.addEventListener('pointercancel',endPtr);
function avg(){let x=0,y=0;pts.forEach(p=>{x+=p.x;y+=p.y});return {x:x/pts.size,y:y/pts.size};}
</script></body></html>"""


class RemoteInputServer:
    def __init__(self, backend: PlatformBackend) -> None:
        self._backend = backend
        self._server: ThreadingHTTPServer | None = None

    def start(self, port: int = 8765) -> None:
        if self._server is not None:
            return
        backend = self._backend

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _origin_allowed(self) -> bool:
                origin = (self.headers.get("Origin") or "").strip()
                if not origin:
                    return True
                host = (self.headers.get("Host") or "").strip().lower()
                if not host:
                    return False
                return origin.lower() in (f"http://{host}", f"https://{host}")

            def do_OPTIONS(self):
                if not self._origin_allowed():
                    self.send_response(403)
                    self.end_headers()
                    return
                self.send_response(204)
                self.end_headers()

            def do_GET(self):
                body = TOUCHPAD_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if not self._origin_allowed():
                    self.send_response(403)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(length, 8192)) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8", errors="ignore"))
                except Exception:
                    data = {}
                if self.path == "/move":
                    backend.mouse_move(int(data.get("dx", 0)), int(data.get("dy", 0)))
                elif self.path == "/click":
                    backend.mouse_click(str(data.get("btn", "left")), bool(data.get("double", False)))
                elif self.path == "/mouse_down":
                    backend.mouse_button(str(data.get("btn", "left")), True)
                elif self.path == "/mouse_up":
                    backend.mouse_button(str(data.get("btn", "left")), False)
                elif self.path == "/scroll":
                    backend.mouse_scroll(int(data.get("delta", 0)))
                elif self.path == "/type":
                    backend.type_text(str(data.get("text", "")))
                elif self.path == "/key":
                    backend.press_special_key(str(data.get("key", "")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

        try:
            srv = ThreadingHTTPServer(("0.0.0.0", int(port)), Handler)
            self._server = srv
            threading.Thread(target=srv.serve_forever, daemon=True, name="DeskLinkTouchpad").start()
            log.info("Remote Touchpad/Keyboard server active on port %s", port)
        except Exception as ex:
            log.error("Remote Touchpad server failed on port %s: %s", port, ex)

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
