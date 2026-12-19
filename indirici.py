"""
Kişisel video indirici (PWA): TikTok / Instagram / X
- Video linki yapıştır -> filigransız indir
- @kullanıcı yaz -> hesabın videolarını listele, seçip indir

Kurulum:   pip install flask yt-dlp
Çalıştır:  APP_PASSWORD=sifren python indirici.py     (Windows: set APP_PASSWORD=sifren)
Aç:        http://127.0.0.1:5000  -> tarayıcı menüsünden "Ana ekrana ekle / Uygulamayı yükle"

Instagram için cookies.txt dosyasını bu dosyanın yanına koy.
"""
import glob
import re
import json
import urllib.error
import urllib.parse
import urllib.request
import os
import shutil
import struct
import tempfile
import zlib
from functools import wraps

import yt_dlp
from flask import Flask, Response, after_this_request, jsonify, request

app = Flask(__name__)
PASSWORD = os.environ.get("APP_PASSWORD", "")
HOST = os.environ.get("HOST", "127.0.0.1")
def _prepare_cookies():
    """Render 'Secret Files' (/etc/secrets/cookies.txt) ya da yanındaki cookies.txt'yi kullanır."""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in ("/etc/secrets/cookies.txt", os.path.join(here, "cookies.txt")):
        if os.path.exists(p):
            dst = os.path.join(tempfile.gettempdir(), "cookies_copy.txt")
            shutil.copyfile(p, dst)
            return dst
    return None


COOKIES = _prepare_cookies()
FMT = "bv*[format_id!=download]+ba/b[format_id!=download]/b"  # filigranlı formatı atla
LIMIT = 300


# ---------- yardımcılar ----------
def auth(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if PASSWORD:
            c = request.authorization
            if not c or c.password != PASSWORD:
                return Response("Giriş gerekli", 401, {"WWW-Authenticate": 'Basic realm="indirici"'})
        return f(*a, **kw)
    return wrapper


def base_opts():
    o = {"quiet": True, "no_warnings": True}
    if COOKIES:
        o["cookiefile"] = COOKIES
    return o


def build_url(q, platform):
    q = q.strip()
    if q.startswith("http"):
        return q
    u = q.lstrip("@").strip("/")
    if not u:
        raise ValueError("Link ya da kullanıcı adı yaz.")
    if platform == "tiktok":
        return f"https://www.tiktok.com/@{u}"
    if platform == "instagram":
        return f"https://www.instagram.com/{u}/"
    raise ValueError("X'te hesap listeleme desteklenmiyor, tek tek video linki yapıştır.")


def clean_name(text, fallback="video", maxlen=80):
    """Açıklamadan hashtag, link ve dosya adında yasak karakterleri temizler."""
    t = text or ""
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[#＃]\w+", " ", t)
    t = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", t)
    t = re.sub(r"\s+", " ", t).strip(" .-_")
    if len(t) > maxlen:
        cut = t[:maxlen]
        t = cut.rsplit(" ", 1)[0] if " " in cut else cut
    return t.strip(" .-_") or fallback


def x_list(user):
    """X hesabındaki videoları gallery-dl ile listeler (çoğunlukla cookies.txt gerekir)."""
    import json
    import subprocess
    import sys

    cmd = [sys.executable, "-m", "gallery_dl", "--dump-json", "--range", f"1-{LIMIT * 3}"]
    if COOKIES:
        cmd += ["--cookies", COOKIES]
    cmd.append(f"https://x.com/{user}/media")
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    try:
        data = json.loads(p.stdout)
    except Exception:
        data = []
    items, seen = [], set()
    for m in data:
        if isinstance(m, list) and len(m) >= 3 and m[0] == 3 and isinstance(m[2], dict):
            meta = m[2]
            tid = str(meta.get("tweet_id") or "")
            if not tid or tid in seen or meta.get("extension") != "mp4":
                continue
            seen.add(tid)
            items.append({"title": clean_name(meta.get("content"), tid, 60),
                          "url": f"https://x.com/{user}/status/{tid}",
                          "thumb": None, "duration": None})
    if not items:
        raise ValueError("X'te video bulunamadı ya da giriş gerekiyor. cookies.txt'ye x.com "
                         "çerezlerini ekle. " + (p.stderr or "")[-200:])
    return items


def ig_list(user):
    """Instagram hesabındaki videoları gallery-dl ile listeler (cookies.txt gerekir)."""
    import json
    import subprocess
    import sys

    cmd = [sys.executable, "-m", "gallery_dl", "--dump-json", "--range", f"1-{LIMIT * 2}"]
    if COOKIES:
        cmd += ["--cookies", COOKIES]
    cmd.append(f"https://www.instagram.com/{user}/posts/")
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    try:
        data = json.loads(p.stdout)
    except Exception:
        data = []
    items, seen = [], set()
    for m in data:
        if isinstance(m, list) and len(m) >= 3 and m[0] == 3 and isinstance(m[2], dict):
            meta = m[2]
            sc = str(meta.get("post_shortcode") or meta.get("shortcode") or "")
            if not sc or sc in seen or meta.get("extension") != "mp4":
                continue
            seen.add(sc)
            items.append({"title": clean_name(meta.get("description"), sc, 60),
                          "url": meta.get("post_url") or f"https://www.instagram.com/p/{sc}/",
                          "thumb": None, "duration": None})
    if not items:
        raise ValueError("Instagram'da video bulunamadı ya da giriş gerekiyor. cookies.txt'ye "
                         "instagram.com çerezlerini ekle. " + (p.stderr or "")[-200:])
    return items


APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
DIRECT = {}  # video sayfası linki -> (doğrudan video url, açıklama)


def apify_run(actor, payload):
    """Apify aracını çalıştırır, sonuç satırlarını döndürür."""
    u = (f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
         f"?token={APIFY_TOKEN}&timeout=240")
    req = urllib.request.Request(u, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=280) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[:300]
        raise ValueError(f"Apify hatası {e.code}: {body}")


def find_mp4(o):
    out = []
    if isinstance(o, str):
        if o.startswith("http") and ".mp4" in o:
            out.append(o)
    elif isinstance(o, dict):
        for v in o.values():
            out += find_mp4(v)
    elif isinstance(o, list):
        for v in o:
            out += find_mp4(v)
    return out


def best_mp4(urls):
    def area(u):
        m = re.search(r"/(\d{3,4})x(\d{3,4})/", u)
        return int(m.group(1)) * int(m.group(2)) if m else 0
    return max(urls, key=area) if urls else None


def ig_apify(user):
    rows = apify_run("apify~instagram-reel-scraper", {"username": [user], "resultsLimit": LIMIT})
    items = []
    for r in rows:
        if not isinstance(r, dict) or r.get("error"):
            continue
        vu = r.get("videoUrl") or best_mp4(find_mp4(r))
        sc = r.get("shortCode")
        post = r.get("url") or (f"https://www.instagram.com/reel/{sc}/" if sc else None)
        if not vu or not post:
            continue
        cap = r.get("caption")
        DIRECT[post] = (vu, cap)
        items.append({"title": clean_name(cap, sc or "video", 60), "url": post,
                      "thumb": r.get("displayUrl"), "duration": r.get("videoDuration")})
    if not items:
        raise ValueError("Instagram'da video bulunamadı (hesap gizli ya da boş olabilir).")
    return items


def x_apify(user):
    rows = apify_run("igolaizola~x-twitter-scraper",
                     {"username": user, "maxItems": LIMIT, "videos": "only", "retweets": "exclude"})
    items, seen = [], set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        tid = str(r.get("id") or r.get("tweetId") or r.get("tweet_id") or "")
        url = r.get("url") or r.get("tweetUrl") or (f"https://x.com/{user}/status/{tid}" if tid else None)
        if not url or url in seen:
            continue
        seen.add(url)
        text = r.get("text") or r.get("fullText") or r.get("full_text")
        vu = best_mp4(find_mp4(r))
        if vu:
            DIRECT[url] = (vu, text)
        items.append({"title": clean_name(text, tid or "video", 60), "url": url,
                      "thumb": None, "duration": None})
    if not items:
        raise ValueError("X'te video bulunamadı.")
    return items


_icons = {}


def make_png(size):
    """Bağımlılıksız basit uygulama ikonu: gradyan zemin + indirme oku."""
    if size in _icons:
        return _icons[size]
    cx = size / 2
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        for x in range(size):
            t = (x + y) / (2 * size)
            r, g, b = int(99 + (236 - 99) * t), int(102 + (72 - 102) * t), int(241 + (153 - 241) * t)
            white = False
            if abs(x - cx) < size * 0.055 and size * 0.22 < y < size * 0.52:
                white = True
            elif size * 0.46 <= y <= size * 0.70:
                half = (size * 0.70 - y) / (size * 0.24) * size * 0.20
                white = abs(x - cx) < half
            elif size * 0.76 < y < size * 0.80 and abs(x - cx) < size * 0.22:
                white = True
            if white:
                r = g = b = 255
            raw += bytes((r, g, b))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
           + chunk(b"IEND", b""))
    _icons[size] = png
    return png


# ---------- API ----------
@app.route("/api/info", methods=["POST"])
@auth
def info():
    d = request.get_json(force=True)
    try:
        q = d.get("q", "").strip()
        if d.get("platform") == "x" and not q.startswith("http"):
            return jsonify({"items": (x_apify if APIFY_TOKEN else x_list)(q.lstrip("@").strip("/"))})
        if d.get("platform") == "instagram" and not q.startswith("http"):
            return jsonify({"items": (ig_apify if APIFY_TOKEN else ig_list)(q.lstrip("@").strip("/"))})
        url = build_url(q, d.get("platform", "tiktok"))
        opts = {**base_opts(), "extract_flat": "in_playlist", "playlistend": LIMIT}
        with yt_dlp.YoutubeDL(opts) as y:
            r = y.extract_info(url, download=False)
        entries = r.get("entries") if r.get("_type") == "playlist" else [r]
        items = []
        for e in entries or []:
            if not e:
                continue
            thumb = e.get("thumbnail") or ((e.get("thumbnails") or [{}])[-1].get("url"))
            items.append({
                "title": clean_name(e.get("description") or e.get("title"), e.get("id") or "video", 60),
                "url": e.get("webpage_url") or e.get("url"),
                "thumb": thumb,
                "duration": e.get("duration"),
            })
        return jsonify({"items": items, "owner": r.get("uploader") or r.get("title")})
    except Exception as ex:
        return jsonify({"error": str(ex)}), 400


@app.route("/api/download")
@auth
def download():
    url = request.args.get("url", "")
    tmp = tempfile.mkdtemp()

    @after_this_request
    def cleanup(resp):
        shutil.rmtree(tmp, ignore_errors=True)
        return resp

    try:
        if url in DIRECT:  # Apify'dan gelen doğrudan video linki
            vu, cap = DIRECT[url]
            vreq = urllib.request.Request(vu, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(vreq, timeout=120) as vr:
                data = vr.read()
            fname = clean_name(cap, "video") + ".mp4"
            return Response(data, mimetype="video/mp4", headers={
                "Content-Disposition": 'attachment; filename="video.mp4"',
                "X-Filename": urllib.parse.quote(fname),
                "Access-Control-Expose-Headers": "X-Filename"})
        opts = {**base_opts(), "format": FMT, "noplaylist": True,
                "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
                "merge_output_format": "mp4"}
        with yt_dlp.YoutubeDL(opts) as y:
            meta = y.extract_info(url, download=True)
        files = glob.glob(os.path.join(tmp, "*"))
        if not files:
            raise RuntimeError("Dosya indirilemedi")
        with open(files[0], "rb") as fh:
            data = fh.read()
        ext = os.path.splitext(files[0])[1] or ".mp4"
        vid = str(meta.get("id") or "video")
        fname = clean_name(meta.get("description") or meta.get("title"), vid) + ext
        return Response(data, mimetype="video/mp4", headers={
            "Content-Disposition": f'attachment; filename="{vid}{ext}"',
            "X-Filename": urllib.parse.quote(fname),
            "Access-Control-Expose-Headers": "X-Filename"})
    except Exception as ex:
        return jsonify({"error": str(ex)}), 400


# ---------- PWA dosyaları (şifresiz, yoksa kurulum çalışmaz) ----------
@app.route("/manifest.json")
def manifest():
    return jsonify({
        "name": "Video İndirici", "short_name": "İndirici", "start_url": "/",
        "display": "standalone", "background_color": "#0b0b12", "theme_color": "#0b0b12",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    })


@app.route("/icon-<int:size>.png")
def icon(size):
    return Response(make_png(512 if size > 256 else 192), mimetype="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.route("/sw.js")
def sw():
    js = ("self.addEventListener('install',()=>self.skipWaiting());"
          "self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
          "self.addEventListener('fetch',()=>{});")
    return Response(js, mimetype="application/javascript")


# ---------- Arayüz ----------
PAGE = r"""<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0b12">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="İndirici">
<link rel="manifest" href="/manifest.json" crossorigin="use-credentials">
<link rel="apple-touch-icon" href="/icon-192.png">
<link rel="icon" href="/icon-192.png">
<title>Video İndirici</title>
<style>
:root{--bg:#0b0b12;--card:#16161f;--line:#262633;--txt:#f2f2f7;--mut:#8b8ba0;--a:#6366f1;--b:#ec4899}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--txt);font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
padding:calc(env(safe-area-inset-top) + 16px) 16px calc(env(safe-area-inset-bottom) + 170px)}
.wrap{max-width:900px;margin:0 auto}
header{display:flex;align-items:center;gap:12px;margin-bottom:20px}
header img{width:44px;height:44px;border-radius:12px}
header h1{font-size:20px;margin:0}header p{margin:2px 0 0;font-size:12px;color:var(--mut)}
.panel{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:14px}
.tabs{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;background:#0f0f17;border-radius:14px;padding:4px;margin-bottom:12px}
.tab{border:0;background:none;color:var(--mut);padding:10px;border-radius:11px;font-size:14px;font-weight:600}
.tab.on{background:linear-gradient(135deg,var(--a),var(--b));color:#fff}
.field{display:flex;gap:8px;margin-bottom:10px}
.field input{flex:1;min-width:0;background:#0f0f17;border:1px solid var(--line);color:var(--txt);border-radius:14px;padding:14px;font-size:16px;outline:none}
.field input:focus{border-color:var(--a)}
.ghost{background:#0f0f17;border:1px solid var(--line);color:var(--txt);border-radius:14px;padding:0 14px;font-size:14px}
.primary{width:100%;border:0;border-radius:14px;padding:14px;font-size:16px;font-weight:700;color:#fff;
background:linear-gradient(135deg,var(--a),var(--b))}
.primary:disabled{opacity:.5}
#status{margin:14px 4px;font-size:14px;color:var(--mut);min-height:20px}
#status.err{color:#ff6b81}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;overflow:hidden;position:relative}
.card.sel{outline:2px solid var(--a)}
.th{position:relative;aspect-ratio:9/14;background:linear-gradient(160deg,#1e1e2c,#12121a)}
.th img{width:100%;height:100%;object-fit:cover;display:block}
.dur{position:absolute;right:8px;bottom:8px;background:#000a;border-radius:8px;padding:2px 7px;font-size:11px}
.chk{position:absolute;left:8px;top:8px;width:24px;height:24px;border-radius:50%;border:2px solid #fff9;background:#0006;
display:flex;align-items:center;justify-content:center;font-size:14px}
.card.sel .chk{background:var(--a);border-color:var(--a)}
.meta{padding:8px 10px 10px}
.t{font-size:12px;line-height:1.35;height:32px;overflow:hidden;color:#d8d8e6}
.dl{margin-top:8px;width:100%;border:0;border-radius:10px;padding:9px;font-weight:600;font-size:13px;background:#232334;color:var(--txt)}
.dl.busy{background:#2a2a40;color:var(--mut)}.dl.ok{background:#14532d;color:#86efac}.dl.bad{background:#5b1a24;color:#fca5a5}
#dock{position:fixed;left:0;right:0;bottom:0;padding:12px 16px calc(env(safe-area-inset-bottom) + 12px);
background:#0b0b12ee;backdrop-filter:blur(14px);border-top:1px solid var(--line);display:none}
#dock .in{max-width:900px;margin:0 auto;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
#dock .cnt{flex:1 1 100%;font-size:14px;color:var(--mut)}
#dock .primary{width:auto;padding:12px 18px;flex:1}
#dock .ghost{flex:1}#dock .ghost:disabled{opacity:.4}
.spin{display:inline-block;width:12px;height:12px;border:2px solid #fff4;border-top-color:#fff;border-radius:50%;
animation:r .7s linear infinite;vertical-align:-2px;margin-right:6px}
@keyframes r{to{transform:rotate(360deg)}}
</style></head><body><div class="wrap">
<header><img src="/icon-192.png" alt=""><div><h1>Video İndirici</h1><p>TikTok · Instagram · X — filigransız</p></div></header>
<div class="panel">
  <div class="tabs" id="tabs">
    <button class="tab on" data-p="tiktok">TikTok</button>
    <button class="tab" data-p="instagram">Instagram</button>
    <button class="tab" data-p="x">X</button>
  </div>
  <div class="field">
    <input id="q" placeholder="Video linki veya @kullanıcı" autocapitalize="off" autocorrect="off" spellcheck="false" enterkeyhint="go">
    <button class="ghost" id="paste">Yapıştır</button>
  </div>
  <button class="primary" id="go">Getir</button>
</div>
<div id="status"></div>
<div class="grid" id="g"></div>
</div>
<div id="dock"><div class="in">
  <div class="cnt" id="cnt"></div>
  <button class="ghost" id="allbtn" style="padding:12px 14px">Tümünü seç</button>
  <button class="ghost" id="dlsel" style="padding:12px 14px">Seçilenleri indir</button>
  <button class="primary" id="dlall">Hepsini indir</button>
</div></div>
<script>
const $=s=>document.querySelector(s);
let platform='tiktok',items=[],sel=new Set(),busy=false;
const esc=s=>(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=s=>s?Math.floor(s/60)+':'+String(Math.floor(s%60)).padStart(2,'0'):'';
function status(t,err){const e=$('#status');e.textContent=t;e.className=err?'err':''}
function setPlatform(p){platform=p;document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('on',b.dataset.p===p))}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>setPlatform(b.dataset.p));
function detect(v){
  if(/tiktok\.com/i.test(v))setPlatform('tiktok');
  else if(/instagram\.com/i.test(v))setPlatform('instagram');
  else if(/(twitter|x)\.com/i.test(v))setPlatform('x');
}
$('#q').addEventListener('input',e=>detect(e.target.value));
$('#q').addEventListener('keydown',e=>{if(e.key==='Enter')go()});
$('#paste').onclick=async()=>{
  try{const t=await navigator.clipboard.readText();$('#q').value=t.trim();detect(t);if(/^https?:/i.test(t.trim()))go()}
  catch(e){status('Panoya erişilemedi, elle yapıştır.',true)}
};
$('#go').onclick=go;
async function go(){
  const q=$('#q').value.trim();if(!q||busy)return;
  $('#go').disabled=true;$('#go').innerHTML='<span class="spin"></span>Getiriliyor';
  status('');$('#g').innerHTML='';items=[];sel.clear();dock();
  try{
    const r=await fetch('/api/info',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({q,platform})});
    const j=await r.json();
    if(j.error){status(j.error.replace(/^ERROR:\s*/,''),true)}
    else{items=j.items;status(items.length?items.length+' video bulundu':'Video bulunamadı',!items.length);render();
      if(items.length===1){sel.add(0);render();dock()}}
  }catch(e){status('Sunucuya ulaşılamadı',true)}
  $('#go').disabled=false;$('#go').textContent='Getir';
}
function render(){
  $('#g').innerHTML=items.map((v,i)=>`<div class="card ${sel.has(i)?'sel':''}" id="c${i}">
  <div class="th" onclick="tog(${i})">${v.thumb?`<img src="${esc(v.thumb)}" referrerpolicy="no-referrer" loading="lazy" onerror="this.remove()">`:''}
  <div class="chk">${sel.has(i)?'✓':''}</div>${v.duration?`<div class="dur">${fmt(v.duration)}</div>`:''}</div>
  <div class="meta"><div class="t">${esc(v.title)}</div><button class="dl" id="b${i}" onclick="one(${i})">İndir</button></div></div>`).join('');
}
function tog(i){sel.has(i)?sel.delete(i):sel.add(i);const c=$('#c'+i);c.classList.toggle('sel',sel.has(i));c.querySelector('.chk').textContent=sel.has(i)?'✓':'';dock()}
function dock(){
  $('#dock').style.display=items.length>1||sel.size?'block':'none';
  $('#cnt').textContent=sel.size?sel.size+' seçili':items.length+' video';
  $('#allbtn').textContent=sel.size===items.length?'Seçimi kaldır':'Tümünü seç';
  $('#dlsel').disabled=!sel.size;
  $('#dlsel').textContent=sel.size?'Seçilenleri indir ('+sel.size+')':'Seçilenleri indir';
}
$('#allbtn').onclick=()=>{if(sel.size===items.length)sel.clear();else items.forEach((_,i)=>sel.add(i));render();dock()};
async function dl(i){
  const b=$('#b'+i);b.className='dl busy';b.innerHTML='<span class="spin"></span>İniyor';
  try{
    const r=await fetch('/api/download?url='+encodeURIComponent(items[i].url));
    if(!r.ok){const j=await r.json().catch(()=>({}));throw new Error(j.error||'hata')}
    const blob=await r.blob(),a=document.createElement('a');
    a.href=URL.createObjectURL(blob);
    a.download=decodeURIComponent(r.headers.get('X-Filename')||'')||('video_'+i+'.mp4');
    document.body.appendChild(a);a.click();a.remove();
    b.className='dl ok';b.textContent='İndi ✓';return true;
  }catch(e){b.className='dl bad';b.textContent='Hata, tekrar dene';b.title=e.message;return false}
}
async function one(i){if(busy)return;busy=true;await dl(i);busy=false}
async function runDl(list){
  if(busy||!list.length)return;busy=true;let n=0;
  for(const i of list){$('#cnt').textContent=`İniyor ${++n}/${list.length}`;await dl(i)}
  busy=false;dock();status('Bitti: '+list.length+' video işlendi');
}
$('#dlsel').onclick=()=>runDl([...sel]);
$('#dlall').onclick=()=>runDl(items.map((_,i)=>i));
if('serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js').catch(()=>{});
</script></body></html>"""


@app.route("/")
@auth
def index():
    return Response(PAGE, mimetype="text/html")


if __name__ == "__main__":
    app.run(host=HOST, port=int(os.environ.get("PORT", "5000")))
