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

def tess(api, im):
    gray = im.convert("L")
    api.SetPageSegMode(7)
    assert api.SetVariable("tessedit_char_whitelist", "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-")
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
    return "".join(chars[v] for j,v in enumerate(ids) if v and (not j or ids[j-1]!=v)).strip()

def main():
    assert platform.system() == "Windows"
    path = assets()
    print("Python", platform.python_version(), "Tesseract", t.tesseract_version(), "ONNX", ort.__version__)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    session = ort.InferenceSession(str(path/"rec.onnx"), opts, providers=["CPUExecutionProvider"])
    chars = [""] + (path/"dict.txt").read_text(encoding="utf-8").splitlines() + [" "]
    apis = {}
    results = []
    try:
        for lang in ("eng", "spa"):
            api = t.PyTessBaseAPI(init=False)
            variables = {"load_system_dawg":"0", "load_freq_dawg":"0"}
            api.InitFull(path=str(path), lang=lang, oem=t.OEM.LSTM_ONLY, variables=variables)
            assert all(api.GetBoolVariable(v) is False for v in variables)
            apis[lang] = api
        for i, (expected, blur) in enumerate([("AbC123xy",0),("B7mK9sWx",.45),("AbC123xy",0),("Zp4T8rM2",.35)]):
            start = time.perf_counter()
            im = render(expected, blur)
            a = tess(apis["eng"], im)
            b = tess(apis["spa"], im)
            c = neural(session, chars, im)
            # Synthetic component test: don't present this as the full application's gate.
            passed = a == expected and c == expected
            results.append({"case":i,"eng_exact":a==expected,"spa_exact":b==expected,"neural_exact":c==expected,"passed":passed,"ms":round((time.perf_counter()-start)*1000)})
        barcode = zxingcpp.create_barcode("SYNTHETIC-QA-ONLY", zxingcpp.BarcodeFormat.QRCode)
        image = np.asarray(zxingcpp.write_barcode_to_image(barcode, scale=6))
        qr_ok = any(x.text=="SYNTHETIC-QA-ONLY" for x in zxingcpp.read_barcodes(image))
        results.append({"case":"qr","passed":qr_ok})
    finally:
        for api in apis.values():
            api.End()
    print(json.dumps(results,indent=2))
    (ROOT/"result.json").write_text(json.dumps(results,indent=2),encoding="utf-8")
    return 0 if all(x["passed"] for x in results) else 1

if __name__ == "__main__":
    raise SystemExit(main())
