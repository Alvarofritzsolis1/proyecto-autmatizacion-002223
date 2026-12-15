"""Read-only DT preflight on a real Windows browser. Never fill or submit a form."""
import json
import re
import time
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

URL = "https://verificador.dirtrab.cl/"
HOSTS = {"verificador.dirtrab.cl", "www.verificador.dirtrab.cl",
         "midt.dirtrab.cl", "www.dt.gob.cl", "dt.gob.cl",
         "ventanilla.dirtrab.cl", "tramites.dt.gob.cl"}

def allowed(url):
    try:
        p=urlsplit(url)
        return p.scheme=="https" and p.hostname in HOSTS and p.port in (None,443) and p.username is None and p.password is None
    except ValueError:
        return False

def inspect(page):
    candidates=[
        (page.get_by_label(re.compile("certificado",re.I)),page.get_by_label(re.compile(r"^clave",re.I))),
        (page.locator('input[placeholder*="certificado" i],input[title*="certificado" i]'),
         page.locator('input[placeholder*="clave" i],input[title*="clave" i]')),
    ]
    visible=page.locator("input:visible:not([type=hidden]):not([type=submit]):not([type=button]):not([type=reset]):not([type=checkbox]):not([type=radio]):not([type=image]):not([type=file])")
    body=page.locator("body").inner_text(timeout=5000)
    by_label=any(n.count()==k.count()==1 and n.is_visible() and k.is_visible() for n,k in candidates)
    fallback=visible.count()==2 and "verificador de documentos" in body.lower()
    button=page.get_by_role("button",name=re.compile(r"^\s*verificar\s*$",re.I))
    alt=page.locator('input[type=submit][value="Verificar" i],input[type=button][value="Verificar" i],input[type=image][alt*="verificar" i],input[type=image][title*="verificar" i]')
    challenge=bool(re.search(r"no soy un robot|no eres un robot|caracteres de la imagen|verificaci[oó]n humana",body,re.I) or page.locator('iframe[src*="captcha"],iframe[src*="turnstile"],input[name*="captcha" i]').count())
    return {"by_label":by_label,"fallback_fields":fallback,"visible_inputs":visible.count(),
            "verify_button_detected":(button.count()==1 and button.is_visible()) or (alt.count()==1 and alt.is_visible()),
            "challenge_detected":challenge,
            "form_detected":by_label or fallback}

def synthetic_downloads(browser):
    """Prove native browser download events with two local-only fixtures."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit
    from pathlib import Path
    import hashlib
    # A small genuine, synthetic PDF; no real certificate or personal data.
    stream=b"BT /F1 12 Tf 20 100 Td (Synthetic QA only) Tj ET"
    objects=[b"<< /Type /Catalog /Pages 2 0 R >>",
             b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
             b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
             b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
             b"<< /Length "+str(len(stream)).encode()+b" >>\nstream\n"+stream+b"\nendstream"]
    data=b"%PDF-1.4\n"
    offsets=[0]
    for i,obj in enumerate(objects,1):
        offsets.append(len(data))
        data+=f"{i} 0 obj\n".encode()+obj+b"\nendobj\n"
    xref=len(data)
    data+=f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    data+=b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets[1:])
    data+=f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    counts={"direct":0,"link":0}
    class Fixture(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def respond(self,body,ctype="text/html; charset=utf-8",attachment=False):
            self.send_response(200)
            self.send_header("Content-Type",ctype)
            self.send_header("Content-Length",str(len(body)))
            if attachment:
                self.send_header("Content-Disposition",'attachment; filename="synthetic.pdf"')
            self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            path=urlsplit(self.path).path
            if path=="/synthetic.pdf":
                return self.respond(data,"application/pdf",True)
            mode=path.lstrip("/")
            if mode not in counts:
                self.send_error(404)
                return
            self.respond(f'<h1>Verificador de Documentos</h1><form method="post" action="/{mode}"><label>N° Certificado<input name="number"></label><label>Clave<input name="key"></label><button>Verificar</button></form>'.encode())
        def do_POST(self):
            mode=urlsplit(self.path).path.lstrip("/")
            if mode not in counts:
                self.send_error(404)
                return
            counts[mode]+=1
            values=parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            if values!={"number":["9999/2026/00000001"],"key":["SyntH123"]}:
                self.send_error(400)
                return
            if mode=="direct":
                return self.respond(data,"application/pdf",True)
            self.respond(b'<a href="/synthetic.pdf">Descargar certificado</a>')
    results={}
    with ThreadingHTTPServer(("127.0.0.1",0),Fixture) as srv:
        worker=threading.Thread(target=srv.serve_forever,daemon=True)
        worker.start()
        base=f"http://127.0.0.1:{srv.server_port}"
        ctx=browser.new_context(accept_downloads=True,service_workers="block")
        try:
            ctx.route("**/*",lambda route: route.continue_() if route.request.url.startswith(base+"/") else route.abort())
            page=ctx.new_page()
            for mode in ("direct","link"):
                page.goto(base+"/"+mode,wait_until="domcontentloaded",timeout=10000)
                page.get_by_label(re.compile("certificado",re.I)).fill("9999/2026/00000001")
                page.get_by_label(re.compile("^clave",re.I)).fill("SyntH123")
                start=time.perf_counter()
                if mode=="direct":
                    with page.expect_download(timeout=10000) as download:
                        page.get_by_role("button",name="Verificar").click(timeout=7000)
                else:
                    page.get_by_role("button",name="Verificar").click(timeout=7000)
                    with page.expect_download(timeout=10000) as download:
                        page.get_by_role("link",name="Descargar certificado").click(timeout=7000)
                actual=Path(download.value.path()).read_bytes()
                results[mode]={"pdf_identical":hashlib.sha256(actual).digest()==hashlib.sha256(data).digest(),
                               "submissions":counts[mode],"ms":round((time.perf_counter()-start)*1000)}
            return results
        finally:
            ctx.close()
            srv.shutdown()
            worker.join(timeout=2)

def main():
    with sync_playwright() as p:
        browser=None
        for channel in ("msedge","chrome"):
            try:
                browser=p.chromium.launch(channel=channel,headless=True)
                break
            except Exception:
                continue
        if browser is None:
            print(json.dumps({"browser_started":False,"submitted":False}))
            return 1
        simulated=synthetic_downloads(browser)
        print(json.dumps({"synthetic_downloads":simulated},ensure_ascii=False,indent=2))
        download_ok=all(x["pdf_identical"] and x["submissions"]==1 for x in simulated.values())
        context=browser.new_context(service_workers="block")
        try:
            # Enforce read-only navigation; do not allow external hosts, POST, or form submission.
            context.route("**/*",lambda route: route.continue_() if route.request.method in ("GET","HEAD") and allowed(route.request.url) else route.abort())
            page=context.new_page()
            start=time.perf_counter()
            try:
                response=page.goto(URL,wait_until="domcontentloaded",timeout=20000)
                page.locator("body").wait_for(timeout=5000)
                result=inspect(page)
                result.update(browser_started=True,channel=channel,http_status=response.status if response else None,load_ms=round((time.perf_counter()-start)*1000),submitted=False,host_allowed=allowed(page.url))
            except Exception as exc:
                # Do not log URLs, response body, cookies or request headers.
                result={"browser_started":True,"channel":channel,"error_type":type(exc).__name__,"submitted":False}
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 0 if download_ok and result.get("form_detected") and result.get("verify_button_detected") and not result.get("challenge_detected") and result.get("http_status")==200 else 1
        finally:
            context.close()
            browser.close()

if __name__=="__main__":
    raise SystemExit(main())
