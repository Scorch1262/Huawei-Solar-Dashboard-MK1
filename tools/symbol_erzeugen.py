"""Erzeugt das App-Symbol (Sonne über Solarmodul) in allen Größen und schreibt
icon.ico sowie solar/icons.py neu.  Nur für Entwickler, braucht Pillow:

    pip install pillow
    python tools/symbol_erzeugen.py
"""
import base64
import os
from PIL import Image, ImageDraw
import math

S=1024
def draw(rounded=False):
    im=Image.new('RGBA',(S,S),(11,14,17,255) if not rounded else (0,0,0,0))
    d=ImageDraw.Draw(im)
    if rounded:
        d.rounded_rectangle([0,0,S-1,S-1],radius=200,fill=(11,14,17,255))
    # dezenter Rahmen-Schimmer
    amber=(245,165,36,255); teal=(45,212,191,255)
    # Sonne
    cx,cy,r=S*0.66,S*0.30,S*0.115
    d.ellipse([cx-r,cy-r,cx+r,cy+r],fill=amber)
    for i in range(10):
        a=math.radians(i*36-90)
        r1,r2=r*1.42,r*1.95
        w=S*0.028
        x1,y1=cx+math.cos(a)*r1,cy+math.sin(a)*r1; x2,y2=cx+math.cos(a)*r2,cy+math.sin(a)*r2
        d.line([x1,y1,x2,y2],fill=amber,width=int(w))
        for (x,y) in ((x1,y1),(x2,y2)): d.ellipse([x-w/2,y-w/2,x+w/2,y+w/2],fill=amber)
    # Solarmodul (perspektivisch)
    tl=(S*0.17,S*0.52); tr=(S*0.75,S*0.52); br=(S*0.86,S*0.84); bl=(S*0.10,S*0.84)
    d.polygon([tl,tr,br,bl],fill=(21,27,33,255))
    def lerp(a,b,t): return (a[0]+(b[0]-a[0])*t, a[1]+(b[1]-a[1])*t)
    W=int(S*0.022)
    cols,rows=4,3
    for i in range(cols+1):
        t=i/cols; d.line([lerp(tl,tr,t),lerp(bl,br,t)],fill=teal,width=W)
    for j in range(rows+1):
        t=j/rows; d.line([lerp(tl,bl,t),lerp(tr,br,t)],fill=teal,width=W)
    for p in (tl,tr,br,bl): d.ellipse([p[0]-W/2,p[1]-W/2,p[0]+W/2,p[1]+W/2],fill=teal)
    # Ständer
    d.line([(S*0.48,S*0.84),(S*0.48,S*0.90)],fill=teal,width=W)
    d.line([(S*0.36,S*0.905),(S*0.60,S*0.905)],fill=teal,width=W)
    return im


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    out = "tools/_symbol"
    os.makedirs(out, exist_ok=True)
    full=draw(False)
    for n in (180,152,167,192,512):
        full.resize((n,n),Image.LANCZOS).convert('RGB').save(f'{out}/icon-{n}.png',optimize=True)
    rnd=draw(True)
    rnd.save('icon.ico',sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])
    rnd.resize((64,64),Image.LANCZOS).save(f'{out}/favicon-64.png',optimize=True)
    pass
    files = {"apple-touch-icon.png": "icon-180.png", "icon-152.png": "icon-152.png", "icon-167.png": "icon-167.png",
             "icon-180.png": "icon-180.png", "icon-192.png": "icon-192.png", "icon-512.png": "icon-512.png",
             "favicon.png": "favicon-64.png"}
    lines = ['"""App-Symbole (PNG), fest eingebaut – keine Zusatzdateien neben der exe nötig.',
             'Erzeugt mit tools/symbol_erzeugen.py (Pillow). Nicht von Hand bearbeiten."""', '', 'import base64', '', '_B64 = {']
    for name, src in files.items():
        b = base64.b64encode(open(f"{out}/{src}", "rb").read()).decode()
        lines.append(f'    "{name}": (')
        lines += [f'        "{b[i:i + 100]}"' for i in range(0, len(b), 100)]
        lines.append('    ),')
    lines += ['}', '', 'ICONS = {"/" + k: base64.b64decode(v) for k, v in _B64.items()}',
              'ICONS["/apple-touch-icon-precomposed.png"] = ICONS["/apple-touch-icon.png"]', '']
    open("solar/icons.py", "w", encoding="utf-8").write("\n".join(lines))
    print("icon.ico und solar/icons.py erneuert")
