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
            return 0 if result.get("form_detected") and result.get("verify_button_detected") and not result.get("challenge_detected") and result.get("http_status")==200 else 1
        finally:
            context.close()
            browser.close()

if __name__=="__main__":
    raise SystemExit(main())
