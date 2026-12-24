"""Procedural office fixture for the offline viewer. Units are metres."""
from functools import lru_cache
from math import cos, sin, pi
from random import Random

from PIL import Image, ImageDraw, ImageFilter


def tint(color, k):
    return tuple(min(255, max(0, round(c*k))) for c in color)


@lru_cache(maxsize=1)
def room():
    rng = Random(71)
    scale = 3
    image = Image.new("RGB", (640*scale, 480*scale), "#c4cdcc")
    pen = ImageDraw.Draw(image)

    def point(x, y, z):
        # Fixed high camera looking down the long side of the worktables.
        u, v = .866*x+.5*y, -.5*x+.866*y
        depth = 6.6 + .866*v - .5*(z-1)
        return (scale*(320+556*u/depth), scale*(229-556*(.5*v+.866*(z-1))/depth))

    def face(color, *points):
        pen.polygon([point(*p) for p in points], color)

    def line(color, width, *points):
        pen.line([point(*p) for p in points], color, max(1, round(scale*width)), joint="curve")

    def rect(x, y, z, w, d, color):
        face(color, (x,y,z), (x+w,y,z), (x+w,y+d,z), (x,y+d,z))

    def front(x, y, z, w, h, color):
        face(color, (x,y,z), (x+w,y,z), (x+w,y,z+h), (x,y,z+h))

    def side(x, y, z, d, h, color):
        face(color, (x,y,z), (x,y+d,z), (x,y+d,z+h), (x,y,z+h))

    def box(x,y,z,w,d,h,c):
        front(x,y,z,w,h,tint(c,.78))
        side(x+w,y,z,d,h,tint(c,.59))
        rect(x,y,z+h,w,d,c)

    def disc(x,y,z,r,color,ratio=1):
        face(color, *((x+r*cos(i*pi/16),y+ratio*r*sin(i*pi/16),z) for i in range(32)))

    def shadow(x,y,z,r,ratio=1):
        for j in range(20):
            size = 1 - j*.043
            alpha = 1 + j//3
            pts=[point(x+r*size*cos(i*pi/16),y+r*ratio*size*sin(i*pi/16),z) for i in range(32)]
            ImageDraw.Draw(image, "RGBA").polygon(pts, (12,20,24,alpha))

    def pot(x,y,z,r):
        shadow(x+r*.4,y,z,r*2)
        for i in range(44):
            a=i*2*pi/44
            b=a+2*pi/44
            face(tint((217,211,191),.76-.19*cos(a)-.08*sin(a)),
                 (x+r*cos(a),y+r*sin(a),z+r*1.7),(x+r*cos(b),y+r*sin(b),z+r*1.7),
                 (x+.76*r*cos(b),y+.76*r*sin(b),z),(x+.76*r*cos(a),y+.76*r*sin(a),z))
        disc(x,y,z+1.7*r,r,(77,68,57))
        for i in range(54):
            a = rng.uniform(0,2*pi)
            h = r*rng.uniform(2.6,7.7)
            l = rng.uniform(1.3,3.9)*r*(1.3-h/r*.09)
            tip = (x+l*cos(a),y+l*sin(a),z+h-r*.8)
            base = (x+l*.37*cos(a),y+l*.37*sin(a),z+h-r*.54)
            line((60,82,44),r*3,(x,y,z+r*1.7),base)
            c = tint((75,109,60),rng.uniform(.5,1.36))
            for direction in (1,-1):
                mid=(base[0]+r*(.65*cos(a)+direction*.43*sin(a)),
                     base[1]+r*(.65*sin(a)-direction*.43*cos(a)),z+h)
                face(c if direction==1 else tint(c,.79),base,mid,tip)

    # Warm concrete wall and floorboards.
    wall, trim, dark = (194,194,182),(55,63,65),(48,55,61)
    rect(-6,-7,0,15,12,(151,139,122))
    for i in range(65):
        x=-5+i*.207
        for j in range(5):
            y=-7+j*2.5+(i%3)*.6
            rect(x,y,0,.203,2.49,tint((166,151,128),rng.uniform(.94,1.04)))
    for i in range(8):
        x=-4+i*1.28
        face((218,199,163),(x,-2,0),(x+1.19,-2,0),(x-1.81,3.6,0),(x-3,3.6,0))
    for i in range(180):
        front(-5,3.6,i*.032,14,.034,tint(wall, .82+.18*min(1,i/60)))
    front(-5,3.59,0,14,.11,trim)
    side(-4,-6,0,9.6,6,(205,211,207))
    side(-3.99,-6,0,9.6,.13,trim)
    for i in range(6):
        y=3.4-1.38*(i+1)
        side(-3.98,y,.57,1.32,3.5,(230,243,244))
        for j in range(7):
            h=rng.uniform(.1,.9)
            side(-3.97,y+j*.18,.6,.17,h,(190,207,213))
            for k in range(int(h/.1)):
                side(-3.96,y+j*.18,.62+k*.1,.12,.06,(220,231,230))
        side(-3.95,y,.55,.05,3.5,trim)
        side(-3.95,y,1.16,1.35,.04,trim)
        box(-4,y,.54,.22,1.38,.07,(235,233,224))
        for j in range(10):
            side(-3.94,y,2.3+j*.085,1.34,.045,(197,194,177))
    # Wall artwork and pin-up board.
    for x,w in ((-2.9,1.34),(-1.36,1.34),(.7,2.9)):
        front(x+.04,3.57,1.17,w,1.69,(127,133,129))
        box(x,3.53,1.22,w,.055,1.68,trim)
        front(x+.036,3.51,1.256,w-.072,1.61,(245,243,232) if w<2 else (149,120,89))
        if w>2:
            for j in range(16):
                front(x+rng.uniform(.1,2.28),3.48,rng.uniform(1.4,2.25),rng.uniform(.19,.47),
                      rng.uniform(.19,.42),rng.choice([(224,222,204),(207,181,122),(191,195,184)]))
        else:
            front(x+.16,3.50,1.6,1,1.1,(180,197,195))
            if x < -2:
                face((58,93,94),(x+.16,3.49,1.65),(x+.16,3.49,1.8),
                     (x+.7,3.49,2.6),(x+1.16,3.49,2.1),(x+1.16,3.49,1.65))
            else:
                front(x+.16,3.49,1.6,1,.5,(61,84,102))
                face((181,111,73),*((x+.7+.28*cos(i*pi/24),3.48,2.14+.28*sin(i*pi/24))
                                     for i in range(48)))
            front(x+.15,3.49,1.44,.48,.045,trim)
    # Cabinets, book spines, equipment boxes.
    for i in range(8):
        x=-3.36+i*.68
        shadow(x+.55,3,0,.77)
        box(x,2.93,.07,.67,.62,.77,(155,158,148))
        box(x,2.91,.84,.68,.64,.04,(205,168,121))
        front(x+.25,2.92,.65,.17,.03,trim)
    for i in range(24):
        x=-2.94+i*.062
        box(x,3.12,.88,.057,.24,rng.uniform(.25,.37),rng.choice([trim,(220,219,202),(126,87,64)]))
    for x in (1.1,1.6):
        box(x,3.05,.88,.47,.39,.26,(167,144,109))
        front(x+.15,3.04,.99,.15,.05,(223,217,196))
    pot(-.13,3.2,.88,.105)
    pot(-3.28,2.25,0,.29)

    def screen(x,y,z,mode):
        shadow(x+.15,y,z,.72,.46)
        box(x-.2,y-.13,z,.4,.27,.024,dark)
        box(x-.055,y,z,.11,.07,.29,dark)
        box(x-.57,y-.06,z+.215,1.14,.055,.657,dark)
        front(x-.55,y-.064,z+.25,1.1,.60,(22,32,42) if mode!=1 else (35,39,42))
        front(x-.55,y-.067,z+.81,1.1,.04,(88,114,128) if mode!=1 else (42,46,50))
        if mode == 0:
            for i in range(16):
                for j in range(3):
                    front(x-.50+j*.31,y-.069,z+.29+i*.03,rng.uniform(.04,.28),.009,
                          rng.choice([(87,131,155),(90,165,150),(126,141,146),(184,156,127)]))
        if mode==2:
            for i in range(19):
                front(x-.46+.05*i,y-.069,z+.3,.04,rng.uniform(.09,.42),(88,156,147))
        box(x-.35,y-.57,z,.7,.24,.025,trim)
        for j in range(5):
            for i in range(15):
                rect(x-.34+i*.045,y-.56+j*.045,z+.026,.037,.036,(89,94,96))
        disc(x+.54,y-.46,z,.053,(60,63,62),1.5)

    def chair(x,y):
        shadow(x,y,0,.8)
        for i in range(5):
            a=i*2*pi/5
            line(trim,4,(x,y,.14),(x+.4*sin(a),y+.4*cos(a),.07))
            disc(x+.4*sin(a),y+.4*cos(a),.045,.046,dark)
        box(x-.05,y-.04,.1,.1,.08,.39,dark)
        box(x-.33,y-.33,.45,.66,.66,.09,(62,71,78))
        for dx in (-.37,.37):
            box(x+dx,y-.18,.44,.038,.05,.3,trim)
            box(x+dx-.025,y-.28,.74,.089,.39,.043,dark)
        for i in range(31):
            a=(i-15)/40
            line((39,45,49) if i in (0,1,29,30) else (65,75,79),3,
                 (x+a*.82,y-.34+a*a*.5,.5),(x+a,y-.45+a*a*.55,1.28-a*a*.36))
        line(trim,6,(x,y-.365,.45),(x,y-.48,1.25))

    def desk(x,y,z,w):
        shadow(x+w*.6,y+.35,0,w*.74,.36)
        for dx in (.08,w-.16):
            for dy in (.06,.89):
                box(x+dx,y+dy,0,.075,.075,z,trim)
        box(x,y,z-.085,w,1,.09,(191,151,107))
        for j in range(74):
            rect(x,y+j/74,z+.006,w,.015,tint((201,165,120),rng.uniform(.96,1.04)))
        for j in range(2):
            screen(x+w*(.23+.5*j),y+.79,z+.01,(0,1)[j] if y>0 else (1,2)[j])
        pot(x+w*.49,y+.66,z+.012,.092)
        for i in range(3):
            box(x+w*.51,y+.15,z+.01+i*.04,.36,.46,.035,[(71,87,98),(201,193,166),(216,218,208)][i])
        chair(x+w*(.83 if y>0 else .72),y-.38)
        chair(x+w*.22,y-.43)

    desk(-2.95,.82,.83,4.68)
    desk(-2.68,-1.61,.87,4.96)
    pot(2.94,1.98,0,.27)
    # Restrained edge falloff typical of a wide angle camera.
    image = image.resize((640,480), Image.Resampling.LANCZOS)
    vignette = Image.new("L", (64,48))
    vignette.putdata([int(9+46*((x-32)**2+(y-24)**2)/1600) for y in range(48) for x in range(64)])
    image.paste((8,16,24), mask=vignette.resize(image.size))
    return image.filter(ImageFilter.GaussianBlur(.32))
