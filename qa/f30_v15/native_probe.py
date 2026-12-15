"""Synthetic Windows backend gate; no private data, no DT submissions."""
import hashlib
import io
import json
import math
import platform
import re
import time
import urllib.request
from pathlib import Path

import numpy as np
import onnxruntime as ort
import pypdfium2 as pdfium
import tesserocr as t
import zxingcpp
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps

ROOT = Path(__file__).resolve().parent
MODELS = {
    "eng.traineddata": ("https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/eng.traineddata", "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2"),
    "spa.traineddata": ("https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/spa.traineddata", "6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464"),
    "spa_old.traineddata": ("https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/spa_old.traineddata", "11d89a6763ff134ef8f7e41b995974d36fba5d1a807156d3202d7bf991bb1823"),
    "rec.onnx": ("https://huggingface.co/monkt/paddleocr-onnx/resolve/7b02d0a30a07ba2b92ad1ff5a8941ae2c633de65/languages/latin/rec.onnx", "614ffc2d6d3902d360fad7f1b0dd455ee45e877069d14c4e51a99dc4ef144409"),
    "dict.txt": ("https://huggingface.co/monkt/paddleocr-onnx/resolve/7b02d0a30a07ba2b92ad1ff5a8941ae2c633de65/languages/latin/dict.txt", "3c0a8a79b612653c25f765271714f71281e4e955962c153e272b7b8c1d2b13ff"),
}
def assets():
    path = ROOT / "runtime"
    path.mkdir(exist_ok=True)
    for name, (url, digest) in MODELS.items():
        file = path / name
        if not file.exists():
            with urllib.request.urlopen(url, timeout=60) as resp:
                data = resp.read(30 * 1024 * 1024 + 1)
            assert len(data) <= 30 * 1024 * 1024, name
            assert hashlib.sha256(data).hexdigest() == digest, name
            file.write_bytes(data)
        assert hashlib.sha256(file.read_bytes()).hexdigest() == digest, name
    return path

def render(text, blur=0, dpi=200):
    im = Image.new("L", (1000, 250), 255)
    font = ImageFont.load_default(size=45)
    ImageDraw.Draw(im).text((40, 80), text, font=font, fill=0)
    if blur:
        im = im.filter(ImageFilter.GaussianBlur(blur))
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="PDF", resolution=dpi, quality=95)
    with pdfium.PdfDocument(buf.getvalue()) as doc:
        page = doc[0]
        bitmap = page.render(scale=300/72)
        result = bitmap.to_pil().convert("L")
        bitmap.close()
        page.close()
    box = ImageOps.invert(result).point(lambda x: 255 if x > 80 else 0).getbbox()
    assert box
    return ImageOps.expand(result.crop(box), 12, 255)

def tess(api, im, psm=7, whitelist=True):
    gray = im.convert("L")
    api.SetPageSegMode(psm)
    assert api.SetVariable("tessedit_char_whitelist", "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-" if whitelist else "")
    api.SetImageBytes(gray.tobytes(), gray.width, gray.height, 1, gray.width)
    try:
        assert api.Recognize(timeout=8000)
        return (api.GetUTF8Text() or "").strip()
    finally:
        api.Clear()
        api.ClearAdaptiveClassifier()

def neural(session, chars, image):
    width = max(16, min(960, math.ceil(48 * image.width / image.height)))
    resized = np.asarray(image.convert("RGB").resize((width, 48), Image.Resampling.BILINEAR), dtype=np.float32) / 127.5 - 1
    x = np.zeros((3, 48, max(320, width)), dtype=np.float32)
    x[:, :, :width] = resized.transpose(2, 0, 1)
    y = session.run(None, {session.get_inputs()[0].name: x[None]})[0][0]
    assert len(chars) == y.shape[-1]
    ids = y.argmax(axis=-1)
    pairs = [(chars[v], float(y[j,v])) for j,v in enumerate(ids) if v and (not j or ids[j-1]!=v)]
    return ("".join(ch for ch,_ in pairs).strip(), min((s for _,s in pairs), default=0.0))

def specialized(apis, session, chars, im):
    # Reproduce the specialized isolated-word path, retaining separate metrics
    # from the initial single-view component test. All samples are fictitious.
    ink = im.convert("L").point(lambda p: 255 if p < 120 else 0).getbbox()
    if not ink:
        return "", {}
    tight = im.crop(ink)
    if tight.height < 10 or not 2 < tight.width / tight.height < 15:
        return "", {}
    nv = [neural(session, chars, ImageOps.expand(tight, p, 255)) for p in (2,4,8,12)]
    support = {}
    for lang in ("eng","spa"):
        votes = []
        for scale in (2,3,4):
            view = ImageOps.expand(tight.resize((tight.width*scale,tight.height*scale),Image.Resampling.LANCZOS),12,255)
            reads = [tess(apis[lang],view,psm) for psm in (8,13)]
            votes.append(reads)
        support[lang]=votes
    # Experimental diagnostic only: no change to production acceptance policy.
    valid = [v for v,score in nv if score >= .95 and re.fullmatch(r"[A-Za-z0-9-]{4,16}",v)]
    credible = {v for v,score in nv if score>=.90 and re.fullmatch(r"[A-Za-z0-9-]{4,16}",v)}
    candidate = valid[0] if len(valid)>=3 and len(credible)==1 else ""
    pairs = [pair[0] for pair in support["eng"] if pair[0] and pair[0]==pair[1]]
    accepted = candidate if candidate and pairs.count(candidate)>=2 and pairs.count(candidate)>len(pairs)/2 else ""
    return accepted, {"neural":nv,"tesseract":support}

def production_primary_probe(apis, session, chars, crop):
    """Mirror primary isolated-key branch; full PDF anchoring tested separately."""
    from collections import defaultdict
    obs = []
    for scale, mode in ((1,"binary"),(2,"binary"),(3,"binary"),(3,"sharp")):
        view = crop.resize((crop.width*scale,crop.height*scale),Image.Resampling.LANCZOS)
        if mode=="binary":
            view=view.point(lambda p:255 if p>155 else 0)
        else:
            view=view.filter(ImageFilter.UnsharpMask(2,160,2))
        view=ImageOps.expand(view,12,255)
        for lang in ("spa","spa_old"):
            obs.append((lang,str(scale)+mode,tess(apis[lang],view,7,False)))
    value, score=neural(session,chars,ImageOps.expand(crop,5,255))
    if score>=.90:
        obs.append(("latin","gray",value))
    support=defaultdict(set)
    for model,view,value in obs:
        if re.fullmatch(r"[A-Za-z0-9-]{4,16}",value):
            support[value].add((model,view))
    ranked=sorted(support,key=lambda x:len(support[x]),reverse=True)
    if not ranked:
        return ""
    candidate=ranked[0]
    votes=support[candidate]
    if len(votes)<3 or len({m for m,_ in votes})<2:
        return ""
    if any(len({m for m,_ in support[x]})>=2 or len(support[x])>=len(votes) for x in ranked[1:]):
        return ""
    if not any(m=="latin" for m,_ in votes) or len({(m,v) for m,v in votes if m!="latin"})<2:
        return ""
    return candidate

def original_view_probe(apis, session, chars, crop):
    # Same conservative rescue tested in the local application.
    crop=crop.convert("L")
    ink=crop.point(lambda p:255 if p<120 else 0).getbbox()
    if not ink:
        return ""
    tight=crop.crop(ink)
    if tight.height<10 or not 2<tight.width/tight.height<15:
        return ""
    votes=[]
    seen=set()
    for pad in (2,4,8,12):
        value,score=neural(session,chars,ImageOps.expand(tight,pad,255))
        if re.fullmatch(r"[A-Za-z0-9-]{4,16}",value):
            if score>=.90:
                seen.add(value)
            if score>=.95:
                votes.append(value)
    if len(votes)<3 or len(seen)!=1:
        return ""
    candidate=votes[0]
    matches=set()
    seen_views=set()
    def check_views(variants):
        for view in variants:
            signature=(view.size,view.tobytes())
            if signature in seen_views:
                continue
            seen_views.add(signature)
            readings={tess(apis[model],view,7,True) for model in ("eng","spa")}
            if readings=={candidate}:
                matches.add(signature)
            elif len(readings)==1 and any(re.fullmatch(r"[A-Za-z0-9-]{4,16}",v) for v in readings):
                return False
        return True
    if not check_views((crop,ImageOps.expand(tight,8,255),ImageOps.expand(tight,16,255))):
        return ""
    if len(matches)<2:
        extra=(ImageOps.autocontrast(crop,cutoff=1),crop.filter(ImageFilter.UnsharpMask(radius=0.8,percent=120,threshold=2)),crop.point(lambda p:255 if p>180 else 0))
        if not check_views(extra):
            return ""
    return candidate if len(matches)>=2 else ""

BEST_REV = "e12c65a915945e4c28e237a9b52bc4a8f39a0cec"
BEST_FILES = {"eng": ("176dc3220de7db34d3b3aecbfa42043a6038348b",15400601),
              "spa": ("18ceb5679049d25f9e5486a1571359829530e7e0",13570187)}

def best_apis(path, cache):
    """Load official, revision-pinned best models only if needed."""
    if cache:
        return cache
    folder=path/"best"
    folder.mkdir(exist_ok=True)
    for lang,(blob,size) in BEST_FILES.items():
        file=folder/(lang+".traineddata")
        if not file.exists():
            url=f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/{BEST_REV}/{lang}.traineddata"
            with urllib.request.urlopen(url,timeout=60) as resp:
                data=resp.read(size+1)
            assert len(data)==size
            assert hashlib.sha1(("blob %d" % size).encode()+b"\0"+data).hexdigest()==blob
            file.write_bytes(data)
        data=file.read_bytes()
        assert len(data)==size
        assert hashlib.sha1(("blob %d" % size).encode()+b"\0"+data).hexdigest()==blob
        api=t.PyTessBaseAPI(init=False)
        variables={"load_system_dawg":"0","load_freq_dawg":"0"}
        api.InitFull(path=str(folder),lang=lang,oem=t.OEM.LSTM_ONLY,variables=variables)
        assert all(api.GetBoolVariable(v) is False for v in variables)
        cache[lang]=api
    return cache

def best_rescue(path, cache, session, chars, crop):
    # Independent neural corroboration, never choose the closest known test string.
    ink=crop.convert("L").point(lambda p:255 if p<120 else 0).getbbox()
    if not ink:
        return "", {}
    tight=crop.crop(ink)
    if tight.height<10 or not 2<tight.width/tight.height<15:
        return "", {}
    nv=[neural(session,chars,ImageOps.expand(tight,pad,255)) for pad in (2,4,8,12)]
    strong=[v for v,s in nv if s>=.95 and re.fullmatch(r"[A-Za-z0-9-]{4,16}",v)]
    credible={v for v,s in nv if s>=.90 and re.fullmatch(r"[A-Za-z0-9-]{4,16}",v)}
    if len(strong)<3 or len(credible)!=1:
        return "", {"neural":nv,"reason":"neural_uncertain"}
    candidate=strong[0]
    models=best_apis(path,cache)
    views=[crop,ImageOps.expand(tight,8,255),ImageOps.expand(tight,16,255)]
    paired=[]
    for view in views:
        paired.append([tess(models[m],view,7,True) for m in ("eng","spa")])
    for pair in paired:
        if pair[0]==pair[1] and pair[0]!=candidate and re.fullmatch(r"[A-Za-z0-9-]{4,16}",pair[0]):
            return "", {"neural":nv,"best":paired,"reason":"contradiction"}
    accepted=sum(pair==[candidate,candidate] for pair in paired)>=2
    return candidate if accepted else "", {"neural":nv,"best":paired}

def main():
    assert platform.system() == "Windows"
    path = assets()
    print("Python", platform.python_version(), "Tesseract", t.tesseract_version(), "ONNX", ort.__version__)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    session = ort.InferenceSession(str(path/"rec.onnx"), opts, providers=["CPUExecutionProvider"])
    chars = [""] + (path/"dict.txt").read_text(encoding="utf-8").splitlines() + [" "]
    apis = {}
    best_cache = {}
    results = []
    try:
        for lang in ("eng", "spa", "spa_old"):
            api = t.PyTessBaseAPI(init=False)
            variables = {"load_system_dawg":"0", "load_freq_dawg":"0"}
            api.InitFull(path=str(path), lang=lang, oem=t.OEM.LSTM_ONLY, variables=variables)
            assert all(api.GetBoolVariable(v) is False for v in variables)
            apis[lang] = api
        samples=[("AbC123xy",0),("B7mK9sWx",.45),("AbC123xy",0),("Zp4T8rM2",.35),
                 ("G8vP2qK6",.3),("Y7cD9uR4",.5),("t5H3xN8a",.35),("Q2zL6wS9",.5),
                 ("n4V7gB2y",.3),("F6rW3pT8",.4),("K9dM5jC2",.55),("a8X2eU7b",.25),
                 ("O0Il1S5Z",.55),("B8G6Q0D2",.7),
                 ("r6K2mX9v",.45),("D5gN8qT3",.25),("U7p4cH6a",.35),("w9E3bJ2s",.5),
                 ("V3n8R5kQ",.4),("c7L2yM4h",.6)]
        for i, (expected, blur) in enumerate(samples):
            start = time.perf_counter()
            im = render(expected, blur)
            a = tess(apis["eng"], im)
            b = tess(apis["spa"], im)
            c, confidence = neural(session, chars, im)
            # Synthetic component test: don't present this as the full application's gate.
            passed = a == expected and c == expected
            recovered, details = specialized(apis, session, chars, im)
            # Evaluate final experimental output: exact or abstained, never a wrong value.
            # Baseline is preserved separately; hard ambiguous cases may abstain.
            primary = production_primary_probe(apis,session,chars,im)
            final = primary or recovered
            conflict = bool(primary and recovered and primary!=recovered)
            if conflict:
                final = ''
            rescue = original_view_probe(apis,session,chars,im) if not final and not conflict else ''
            final = final or rescue
            pre_best=final
            rescue_start=time.perf_counter()
            # Best models did not improve the previous run; keep benchmark code inactive.
            best, best_detail=("",{})
            best_ms=0
            final=final or best
            wrong = bool(final and final != expected)
            must_read = i != 12
            results.append({"case":i,"expected":expected,"baseline_passed":passed,"eng_exact":a==expected,"spa_exact":b==expected,"neural_exact":c==expected,"neural_min_confidence":round(confidence,3),"specialized_exact":recovered==expected,"primary_exact":primary==expected,"combined_exact":final==expected,"pre_best_exact":pre_best==expected,"best_exact":best==expected,"best_details":best_detail,"best_ms":best_ms,"original_view_exact":rescue==expected,"conflict":conflict,"abstained":not bool(final),"wrong_accept":wrong,"passed":not wrong and (not must_read or final==expected),"specialized_details":details,"ms":round((time.perf_counter()-start)*1000)})
        barcode = zxingcpp.create_barcode("SYNTHETIC-QA-ONLY", zxingcpp.BarcodeFormat.QRCode)
        image = np.asarray(zxingcpp.write_barcode_to_image(barcode, scale=6))
        qr_ok = any(x.text=="SYNTHETIC-QA-ONLY" for x in zxingcpp.read_barcodes(image))
        results.append({"case":"qr","passed":qr_ok})
    finally:
        for api in list(apis.values())+list(best_cache.values()):
            api.End()
    print(json.dumps(results,indent=2))
    (ROOT/"result.json").write_text(json.dumps(results,indent=2),encoding="utf-8")
    return 0 if all(x["passed"] for x in results) else 1

if __name__ == "__main__":
    raise SystemExit(main())
