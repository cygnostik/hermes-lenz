"""Regenerate the Marketplace and README art with Pillow and macOS system fonts."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import math, random
OUT=Path(__file__).resolve().parent
W,H,S=1200,600,2
INK=(28,27,33); CREAM='#FFF1D6'; GOLD='#F4BB6D'; PALE='#F6D9A7'
im=Image.new('RGBA',(W*S,H*S));d=ImageDraw.Draw(im)
def layer():return Image.new('RGBA',im.size)
def xy(p):return tuple(round(a*S) for a in p)
def line(pts,col,w:float=1):d.line([xy(p) for p in pts],fill=col,width=max(1,round(w*S)))
def arc(box,a,b,col,w:float=1):d.arc(xy(box),a,b,fill=col,width=max(1,round(w*S)))
def circ(x,y,r,col,w=0):
    box=xy((x-r,y-r,x+r,y+r));d.ellipse(box,fill=None if w else col,outline=col if w else None,width=max(1,round(w*S)))
def font(kind,sz):return ImageFont.truetype({'bold':'/System/Library/Fonts/Supplemental/Arial Bold.ttf','plain':'/System/Library/Fonts/Supplemental/Arial.ttf','mono':'/System/Library/Fonts/Menlo.ttc'}[kind],sz*S)
def text(x,y,s,kind,size,color,track:float=0):
    f=font(kind,size)
    for i,c in enumerate(s):d.text(xy((x+f.getlength(s[:i])/S+i*track,y)),c,font=f,fill=color,anchor='ls')
# Freeform local scrims; the host canvas remains open. No rectangle or site-color fill.
mask=Image.new('L',(W,H));md=ImageDraw.Draw(mask);md.ellipse((44,163,600,438),fill=235);md.ellipse((615,95,1147,494),fill=244);mask=mask.filter(ImageFilter.GaussianBlur(44));im.paste((*INK,255),(0,0,im.width,im.height),mask.resize(im.size,Image.Resampling.BICUBIC));d=ImageDraw.Draw(im)
# An offset calibrated orbital plate, split arcs rather than a closed bezel.
cx,cy=879,305
for r,start,end,c,w in [(236,195,307,'#836644',1),(236,320,398,'#745F48',1),(223,207,325,'#544A40',1),(223,19,128,'#695541',1),(235,60,120,'#9E7C51',1)]:arc((cx-r,cy-r,cx+r,cy+r),start,end,c,w)
for a in list(range(204,317,2))+list(range(37,127,2)):
    rad=math.radians(a);l=12 if a%10<2 else 4;line([(cx+(242-l)*math.cos(rad),cy+(242-l)*math.sin(rad)),(cx+242*math.cos(rad),cy+242*math.sin(rad))],'#9F8056' if l==12 else '#655747',1)
# Engraved lunar study, drawn as illuminated chords with a shifting terminator.
mx,my,R=989,144,44
circ(mx,my,R,'#3D3834');circ(mx,my,R,'#D2A976',1)
rng=random.Random(8)
for i in range(-42,44,3):
    t=math.sqrt(max(0,R*R-i*i)); left=-.25*t+i*.15; right=t-1
    if right>left:line([(mx+left,my+i),(mx+right,my+i)],rng.choice(['#E6C292','#D7AB78','#ECCFA4']),1.5)
for x,y,r in [(1006,131,5),(998,163,7),(1011,151,3),(989,118,2)]:arc((x-r,y-r,x+r,y+r),20,230,'#8C7258',1.4)
# Headline: the original promise gets first visual priority.
line([(59,197),(86,197)],GOLD,3);text(99,204,'Lenz for Hermes','mono',23,GOLD,.5)
text(54,307,'Fact-check','bold',104,CREAM,-5.3);text(55,404,'your drafts','bold',104,CREAM,-5.3)
# Open specimen: one guide line, no bounding UI card.
line([(649,240),(649,401)],'#987549',1.2);line([(649,241),(649,263)],GOLD,3)
text(670,258,'QUICK CHECK PREVIEW','mono',19,GOLD,1.5)
text(668,318,'Earth has one','bold',46,CREAM,-1.7);text(668,365,'natural moon.','bold',46,CREAM,-1.7)
line([(670,390),(1015,390)],'#806948',1);text(670,425,'1 credit max.','mono',29,PALE);text(670,457,'Nothing sent.','mono',29,PALE)
out=im.resize((W,H),Image.Resampling.LANCZOS)
# Clean the outer alpha floor after blur (continuous envelope).
a=out.getchannel('A');a.putdata([round(v*min(1,x/24,(1199-x)/24,y/24,(599-y)/24)) for y in range(H) for x,v in enumerate(a.crop((0,y,W,y+1)).tobytes())]);out.putalpha(a)
# The README hero preserves the composition's full 2:1 aspect ratio.
out.save(OUT/'readme-hero.png', optimize=True)
# The current Marketplace uses centered cover in both the wide card and
# nearly square phone header. Protect the text in their shared crop instead of
# filling the 2:1 export with text that gets cut off in the phone header.
canvas = Image.new('RGBA', (1200, 800))
canvas.alpha_composite(out.resize((816, 408), Image.Resampling.LANCZOS), (230, 194))
canvas.save(OUT/'catalog-banner.png', optimize=True)