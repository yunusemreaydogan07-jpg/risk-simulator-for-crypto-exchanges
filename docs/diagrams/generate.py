# Kullanım: python3 docs/diagrams/generate.py docs/diagrams
# Whiteboard koordinatlarıyla mimari.svg ve akislar.svg dosyalarını üretir.
import html, sys, os
OUT = sys.argv[1]
INK="#1f2937"; GREY="#6b7280"; PROC="#f3f4f6"; TRUTH="#fde68a"; STREAM="#e0f2fe"
FONT="font-family='Inter,Segoe UI,Helvetica,Arial,sans-serif'"
CW=6.9  # approx char width at 13px

def wrap(text, width_px, cw=CW):
    out=[]
    for para in text.split("\n"):
        words=para.split(" "); line=""
        for w in words:
            t=(line+" "+w).strip()
            if len(t)*cw>width_px and line:
                out.append(line); line=w
            else: line=t
        out.append(line)
    return out

class SVG:
    def __init__(s,w,h): s.w,s.h,s.parts=w,h,[]
    def add(s,x): s.parts.append(x)
    def text(s,x,y,t,size=13,bold=False,anchor="start",color=INK):
        s.add(f"<text x='{x}' y='{y}' font-size='{size}' {FONT} fill='{color}' text-anchor='{anchor}'"+(" font-weight='700'" if bold else "")+f">{html.escape(t)}</text>")
    def block_text(s,x,y,w,h,t,size=13,align="center"):
        lines=[]
        for i,para in enumerate(t.split("\n")):
            bold = para.startswith("**") and "**" in para[2:]
            if bold:
                head=para[2:].split("**",1)
                for l in wrap(head[0]+head[1], w-24, CW*size/13*1.05): lines.append((l,True)); 
            else:
                for l in wrap(para, w-24, CW*size/13): lines.append((l,False))
        lh=size*1.4; top=y+h/2-lh*len(lines)/2+size*1.0
        for i,(l,b) in enumerate(lines):
            if align=="center": s.text(x+w/2,top+i*lh,l,size,b,"middle")
            else: s.text(x+12,top+i*lh,l,size,b)
    def rounded(s,x,y,w,h,t,fill=PROC,stroke=GREY,dash=False,align="center",size=13):
        s.add(f"<rect x='{x}' y='{y}' width='{w}' height='{h}' rx='12' fill='{fill}' stroke='{stroke}' stroke-width='1.5'"+(" stroke-dasharray='6 4'" if dash else "")+"/>")
        s.block_text(x,y,w,h,t,size,align)
    def queue(s,x,y,w,h,t):
        s.add(f"<rect x='{x}' y='{y}' width='{w}' height='{h}' rx='6' fill='{STREAM}' stroke='#0369a1' stroke-width='1.5'/>")
        s.add(f"<line x1='{x+10}' y1='{y}' x2='{x+10}' y2='{y+h}' stroke='#0369a1' stroke-width='1.2'/><line x1='{x+w-10}' y1='{y}' x2='{x+w-10}' y2='{y+h}' stroke='#0369a1' stroke-width='1.2'/>")
        s.block_text(x,y,w,h,t)
    def db(s,x,y,w,h,t,fill,stroke=GREY,dash=False):
        ry=10; d=" stroke-dasharray='6 4'" if dash else ""
        s.add(f"<path d='M{x},{y+ry} L{x},{y+h-ry} A{w/2},{ry} 0 0 0 {x+w},{y+h-ry} L{x+w},{y+ry}' fill='{fill}' stroke='{stroke}' stroke-width='1.5'{d}/>")
        s.add(f"<ellipse cx='{x+w/2}' cy='{y+ry}' rx='{w/2}' ry='{ry}' fill='{fill}' stroke='{stroke}' stroke-width='1.5'{d}/>")
        s.block_text(x,y+ry,w,h-ry,t)
    def cloud(s,x,y,w,h,t):
        s.add(f"<rect x='{x}' y='{y}' width='{w}' height='{h}' rx='{h/2}' fill='#ffffff' stroke='{INK}' stroke-width='1.5' stroke-dasharray='6 4'/>")
        s.block_text(x,y,w,h,t)
    def frame(s,x,y,w,h,title,size=18):
        s.add(f"<rect x='{x}' y='{y}' width='{w}' height='{h}' rx='14' fill='#ffffff' stroke='#d1d5db' stroke-width='1.5'/>")
        s.text(x+4,y-10,title,size,True)
    def arrow(s,pts,dash=False,both=False,label=None,lpos=None):
        d="M"+" L".join(f"{a},{b}" for a,b in pts)
        s.add(f"<path d='{d}' fill='none' stroke='{INK}' stroke-width='1.6'"+(" stroke-dasharray='6 5'" if dash else "")+" marker-end='url(#h)'"+(" marker-start='url(#hs)'" if both else "")+"/>")
        if label:
            lx,ly=lpos; tw=len(label)*6.6+10
            s.add(f"<rect x='{lx-tw/2}' y='{ly-14}' width='{tw}' height='18' rx='4' fill='#ffffff'/>")
            s.text(lx,ly,label,12,False,"middle",GREY)
    def save(s,path):
        head=(f"<svg xmlns='http://www.w3.org/2000/svg' width='{s.w}' height='{s.h}' viewBox='0 0 {s.w} {s.h}'>"
              f"<defs><marker id='h' viewBox='0 0 10 10' refX='9' refY='5' markerWidth='8' markerHeight='8' orient='auto'><path d='M0,0 L10,5 L0,10 z' fill='{INK}'/></marker>"
              f"<marker id='hs' viewBox='0 0 10 10' refX='1' refY='5' markerWidth='8' markerHeight='8' orient='auto'><path d='M10,0 L0,5 L10,10 z' fill='{INK}'/></marker></defs>"
              f"<rect width='100%' height='100%' fill='#ffffff'/>")
        open(path,"w",encoding="utf-8").write(head+"".join(s.parts)+"</svg>")

def hvh(a,b,mx): return [a,(mx,a[1]),(mx,b[1]),b]

# ---------- 1. Mimari (tahta koordinatları, y-200 kaydırma) ----------
OY=-190
def Y(y): return y+OY
S=SVG(1720,760)
S.frame(10,Y(230),1700,700,"1 · Bileşenler ve veri akışı (taslak)")
for i,l in enumerate(wrap("Ana prensip: canlıda fiyatları ingest, replay'de simulator yayınlar. Akışlardan sonraki her şey iki modda da aynı koddur; FTX replay'inde test ettiğimiz şey canlıda çalışacak kodun kendisidir.",640,7.4)):
    S.text(400,Y(286)+i*21,l,14,i==0 and False)
S.text(400,Y(286)-0,"",14)
# key
S.add(f"<rect x='1100' y='{Y(270)}' width='60' height='28' rx='8' fill='{TRUTH}' stroke='{GREY}'/>"); S.text(1172,Y(289),"tek doğruluk kaynağı",13)
S.add(f"<rect x='1100' y='{Y(310)}' width='60' height='28' rx='8' fill='#fff' stroke='{INK}' stroke-dasharray='6 4'/>"); S.text(1172,Y(329),"dış kaynak / dosya",13)
S.arrow([(1100,Y(356)),(1160,Y(356))],dash=True); S.text(1172,Y(361),"sadece replay modunda",13)
X=lambda x:x+10
# Redis container
S.add(f"<rect x='{X(366)}' y='{Y(414)}' width='268' height='488' rx='12' fill='#f8fafc' stroke='#94a3b8' stroke-width='1.5'/>")
S.text(X(370),Y(404),"Redis Streams",14,True)
W,H=220,104
S.cloud(X(40),Y(270),W,H,"Binance · OKX\ncanlı fiyat, emir defteri")
S.rounded(X(40),Y(438),W,H,"**ingest**\nfiyat çeker, medyan alır, sapan kaynağı eler")
S.rounded(X(40),Y(606),W,H,"**simulator**\nnormal gün akışı + kriz senaryoları; replay'de fiyatı da yayınlar")
S.db(X(40),Y(774),W,H,"data.binance.vision arşivi (parquet) + senaryo YAML","#ffffff",INK,True)
S.queue(X(390),Y(438),W,H,"**prices**")
S.queue(X(390),Y(606),W,H,"**transfers**\nyatırma · çekme · iç transfer")
S.queue(X(390),Y(774),W,H,"**trades**\nyalnızca house'a karşı işlemler")
S.rounded(X(740),Y(438),W,H,"**risk-engine**\nTL değerleme ve anlık metrikler; periyodik VaR/ES ve stres")
S.db(X(740),Y(606),W,H,"**PostgreSQL**\ndefter + metrik, ihlal ve not geçmişi",TRUTH)
S.rounded(X(740),Y(774),W,H,"**ledger-writer**\nolay → yevmiye kaydı; idempotent, gruplu commit")
S.rounded(X(1090),Y(438),W,H,"**limit-engine**\nyeşil / sarı / kırmızı; ihlal kaydı + aksiyon önerisi")
S.rounded(X(1440),Y(438),W,H,"**AI agent**\nkırmızıda not yazar; araçları yalnızca api'nin okuma uçları")
S.rounded(X(1440),Y(606),W,H,"**api** (FastAPI)\nokuma uçları + SSE canlı yayın")
S.rounded(X(1440),Y(774),W,H,"**dashboard** (Next.js)\nrisk ekibi izler; insan onayı burada")
c=lambda x,y:(X(x),Y(y))
S.arrow([c(150,374),c(150,438)])
S.arrow([c(150,774),c(150,710)],dash=True)
S.arrow([c(260,490),c(390,490)])
S.arrow([c(260,658),c(390,658)])
S.arrow(hvh(c(260,658),c(390,826),X(325)))
S.arrow(hvh(c(260,658),c(390,490),X(325)),dash=True)
S.arrow([c(610,490),c(740,490)])
S.arrow(hvh(c(610,658),c(740,826),X(675)))
S.arrow([c(610,826),c(740,826)])
S.arrow([c(850,774),c(850,710)])
S.arrow([c(850,606),c(850,542)])
S.arrow([c(960,490),c(1090,490)],label="metrics akışı",lpos=(X(1025),Y(482)))
S.arrow([c(1310,490),c(1440,490)],label="kırmızı ihlal",lpos=(X(1375),Y(482)))
S.arrow([c(1550,542),c(1550,606)],both=True)
S.arrow([c(960,658),c(1440,658)],label="okur",lpos=(X(1200),Y(650)))
S.arrow([c(1550,710),c(1550,774)],both=True)
S.save(os.path.join(OUT,"mimari.svg"))

# ---------- 2. Örnek akışlar ----------
OY2=-970
Y2=lambda y:y+OY2
T=SVG(1720,620)
T.frame(10,Y2(1010),1700,550,"2 · Örnek akışlar: bir olay sistemde nasıl ilerler")
T.text(X(40),Y2(1066),"Akış A — BTC fiyatı %5 düştü (canlı mod)",15,True)
xs=[40,310,580,850,1120,1390]; w,h=206,112
A=["**1 · ingest**\n3 kaynaktan BTC; medyan 3.325.000 TL, sapma yok → prices",
   "**2 · risk-engine**\nson fiyatı günceller; deftere dokunmaz",
   "**3 · TL değerleme**\nhouse'taki 10 BTC: 35,0 → 33,25 mn TL; özsermaye 77,75 → 76,0 mn",
   "**4 · anlık metrikler**\nnet pozisyon, en büyük pay, HHI → metrics. Müşterinin 300 BTC'si özsermayeyi etkilemez",
   "**5 · limit-engine**\neşikleri kontrol eder; renk değişmediyse olay üretmez",
   "**6 · dashboard**\napi SSE ile yeni rakamlar; uçtan uca < 2 sn"]
B=["**1 · simulator**\nwithdrawal olayı, event_id w-1842 → transfers",
   "**2 · ledger-writer**\nidempotency_key sim:w-1842 yeni mi? evet → yaz",
   "**3 · yevmiye**\nhot_wallet −0,5 BTC, customer_pool +0,5 BTC; COMMIT'te trigger toplam = 0 doğrular",
   "**4 · risk-engine**\nCOMMIT sonrası haber alır, yeni bakiyeyi okur (açık soru 4)",
   "**5 · LCR yeniden**\nsıcak cüzdan ve müşteri borcu birlikte azaldı; oran pek değişmez",
   "**6 · limit-engine → dashboard**\neşik aşılmadıysa yalnızca rakamlar güncellenir"]
for row,yy in ((A,1080),(B,1260)):
    for i,t in enumerate(row):
        T.rounded(X(xs[i]),Y2(yy),w,h,t,align="left",size=12.5)
        if i: T.arrow([(X(xs[i-1]+w),Y2(yy+h/2)),(X(xs[i]),Y2(yy+h/2))])
T.text(X(40),Y2(1246),"Akış B — Müşteri 0,5 BTC çekti (canlı veya replay, aynı yol)",15,True)
T.rounded(X(175),Y2(1436),476,96,"**Aynı olay tekrar gelirse** (Redis yeniden teslimi)\naynı içerik → yazılmaz (created=False)\nfarklı içerik → IdempotencyConflictError → dead-letter akışı",align="left",size=12.5)
T.arrow([(X(413),Y2(1372)),(X(413),Y2(1436))])
T.rounded(X(900),Y2(1436),700,96,"**Olay zarfı (her akışta aynı)**\nevent_id · event_type · event_time · source · payload\nidempotency_key = source:event_id — sistem saati değil, her zaman event_time kullanılır",align="left",size=12.5)
T.save(os.path.join(OUT,"akislar.svg"))
print("ok")
