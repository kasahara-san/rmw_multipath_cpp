"""Generate the README animations: python3 docs/make_animations.py"""
import math,random
from pathlib import Path
OUT=Path(__file__).resolve().parent
BLUE,GREEN,AMBER,RED='#5b9dff','#3ddc97','#ffb454','#ff5d6c'
CSS='''text{font-family:ui-sans-serif,-apple-system,"Segoe UI",Helvetica,Arial,sans-serif;fill:#eef3fb}
.m{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}.d{fill:#8b9bb4}
.still{display:none}@media (prefers-reduced-motion:reduce){.mv{display:none}.still{display:inline}}'''
def comet(i,c): return (f'<linearGradient id="t{i}"><stop offset="0" stop-color="{c}" stop-opacity="0"/><stop offset="1" stop-color="{c}" stop-opacity=".85"/></linearGradient>'
  f'<g id="{i}"><path d="M-34 0L0 -3.6V3.6Z" fill="url(#t{i})"/><circle r="9" fill="{c}" opacity=".18"/><circle r="4.6" fill="{c}"/></g>')
def doc(w,h,title,desc,body):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-labelledby="t s">\n<title id="t">{title}</title><desc id="s">{desc}</desc>\n<style>{CSS}</style>\n'
     f'<defs><radialGradient id="bg" cx=".5" cy=".55" r=".75"><stop offset="0" stop-color="#16233f"/><stop offset="1" stop-color="#0a101d"/></radialGradient>{comet("b",BLUE)}{comet("g",GREEN)}{comet("a",AMBER)}</defs>\n'
     f'<rect width="{w}" height="{h}" rx="18" fill="url(#bg)"/>\n'+'\n'.join(body)+'\n</svg>\n')
def f(x): return f'{x:.4f}'.rstrip('0').rstrip('.') or '0'
def anim(attr,T,pts,mode=''):
    return f'<animate attributeName="{attr}" dur="{T}s" repeatCount="indefinite"{mode} keyTimes="{";".join(f(t/T) for t,_ in pts)}" values="{";".join(str(v) for _,v in pts)}"/>'
def fade(T,a,b,on=1,off=0,r=.3): return anim('opacity',T,[(0,off),(a,off),(a+r,on),(b,on),(b+r,off),(T,off)])
def mover(T,d,frames,shape,rot=True):
    """frames: [(time, fraction)], first to last visible. Wraps round the loop."""
    fr=[]
    t0,t1=frames[0][0],frames[-1][0]
    assert t1-t0<T
    def at(t):
        for (a,p),(b,q) in zip(frames,frames[1:]):
            if a<=t<=b: return p+(q-p)*((t-a)/(b-a) if b>a else 0)
    if t1<=T:
        fr=[(0,frames[0][1])]+frames+[(T,frames[-1][1])]
        op=[(0,0),(t0,1),(t1,0)] if t0>0 else [(0,1),(t1,0)]
    else:
        fr=[(0,at(T))]+[(t-T,p) for t,p in frames if t>T]+[(t,p) for t,p in frames if t<T]+[(T,at(T))]
        op=[(0,1),(t1-T,0),(t0,1)]
    return (f'<g opacity="0">{shape}<animateMotion dur="{T}s" repeatCount="indefinite" calcMode="linear"{" rotate=%sauto%s"%(chr(34),chr(34)) if rot else ""} path="{d}" keyTimes="{";".join(f(t/T) for t,_ in fr)}" keyPoints="{";".join(f(p) for _,p in fr)}"/>'
      +anim('opacity',T,op,' calcMode="discrete"')+'</g>')
def use(i): return f'<use href="#{i}"/>'
# icons, centred on (x,y)
def robot(x,y): return (f'<g transform="translate({x} {y})" fill="none" stroke="#dbe6f8" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">'
  '<rect x="-46" y="24" width="68" height="20" rx="10"/><path d="M-36 24V4H-6L8 24"/><path d="M-6 6L16 -28L44 -10"/><path d="M44 -10L50 12L32 14L36 2Z"/><circle cx="-30" cy="34" r="2"/><circle cx="6" cy="34" r="2"/></g>')
def desk(x,y): return (f'<g transform="translate({x} {y})" fill="none" stroke="#dbe6f8" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">'
  f'<rect x="-46" y="-32" width="92" height="60" rx="8"/><path d="M0 28V44M-20 44H20"/><path d="M-30 8L-14 -8L0 2L28 -16" stroke="{GREEN}"/></g>')
X0,X1=168,792
def link(y,mid): return f'M{X0} {mid}C{X0+110} {mid} {X0+90} {y} {X0+210} {y}H{X1-210}C{X1-90} {y} {X1-110} {mid} {X1} {mid}'
def rlink(y,mid): return f'M{X1} {mid}C{X1-110} {mid} {X1-90} {y} {X1-210} {y}H{X0+210}C{X0+90} {y} {X0+110} {mid} {X0} {mid}'
def still(ys,mid): return '<g class="still">'+''.join(f'<circle cx="{x}" cy="{y}" r="4.6" fill="{c}"/>' for y in ys for x,c in((400,BLUE),(440,GREEN),(520,BLUE),(560,GREEN)))+'</g>'
def label(y,n): return f'<text x="480" y="{y-16}" text-anchor="middle" font-size="15" class="d">{n}</text>'

def box(c,s): return f'<rect x="{-s/2}" y="{-s/2}" width="{s}" height="{s}" rx="{s/4.4:.1f}" fill="{c}"/>'
def legend(cx,y,keys='bg'):
    """What each moving mark is, centred on cx."""
    items=dict(b=('Command',98),g=('State',72),a=('Log',60),x=('Not allowed',110))
    x=cx-(sum(items[k][1] for k in keys)+26*(len(keys)-1))/2; o=''
    for k in keys:
        n,w=items[k]; c=dict(b=BLUE,g=GREEN,a=AMBER,x='#8b9bb4')[k]
        o+=f'<g transform="translate({x+7:.0f} {y})">'+(box(c,14) if k=='a' else f'<circle r="6" fill="{c}"/>')+f'<text x="15" y="5" font-size="16">{n}</text></g>'; x+=w+26
    return o

# 1 ---- hero
def hero():
    T,mid=6,262; L=[('Wired',172),('Wi-Fi',262),('Mesh',352)]
    rnd=random.Random(4); b=[]
    b.append('<text x="480" y="62" text-anchor="middle" class="m" font-size="34" font-weight="700">rmw_multipath_cpp</text>'
             '<text x="480" y="96" text-anchor="middle" font-size="19" class="d">Every link. At once.</text>')
    for n,y in L: b.append(f'<path d="{link(y,mid)}" fill="none" stroke="#2d4066" stroke-width="2"/>{label(y,n)}')
    b.append('<g class="mv">')
    for k,(n,y) in enumerate(L):
        for c,p,num in(('g',link,11),('b',rlink,7)):
            for i in range(num):
                t=((i+k/3)*T/num+rnd.uniform(-.1,.1))%T
                b.append(mover(T,p(y,mid),[(t,0),(t+1.9,1)],use(c)))
    b+=['</g>',still([y for _,y in L],mid),robot(108,mid),desk(852,mid),legend(480,402)]
    return doc(960,430,'rmw_multipath_cpp','A robot and a control PC exchange ROS 2 traffic over wired, Wi-Fi and mesh links at the same time.',b)

# 2 ---- priority
def priority():
    T,H=8,470; b=[]; Y=dict(b=165,g=250,a=335); mid=250; DROP=415
    cols=((236,'L7',{'b':'/cmd','g':'/state','a':'/log'}),(446,'L4',{'b':':28000','g':':28001','a':':28002'}),(656,'L3',{'b':'DSCP 46','g':'DSCP 26','a':'DSCP 0'}))
    b.append('<text x="480" y="52" text-anchor="middle" font-size="28" font-weight="700">Commands first.</text>')
    col=dict(b=BLUE,g=GREEN,a=AMBER)
    def lane(y): return f'M92 {mid}C150 {mid} 150 {y} 215 {y}H735C775 {y} 770 {mid} 805 {mid}'
    outs=[165,250,335]
    for y in Y.values(): b.append(f'<path d="{lane(y)}" fill="none" stroke="#2d4066" stroke-width="2"/>')
    b.append(f'<path d="M92 {mid}C150 {mid} 150 {DROP} 215 {DROP}H236" fill="none" stroke="#2d4066" stroke-width="2" stroke-dasharray="3 6"/>')
    for y in outs: b.append(f'<path d="M805 {mid}C850 {mid} 850 {y} 900 {y}H960" fill="none" stroke="#2d4066" stroke-width="2"/>')
    # packets: full path = lane + one link
    def bez(p0,p1,p2,p3,n=400):
        P=lambda t:tuple((1-t)**3*a+3*(1-t)**2*t*c+3*(1-t)*t*t*d+t**3*e for a,c,d,e in zip(p0,p1,p2,p3))
        q=[P(i/n) for i in range(n+1)]; return sum(math.dist(u,v) for u,v in zip(q,q[1:]))
    v=270; mv=[]
    def geo(y,o):
        a=bez((92,mid),(150,mid),(150,y),(215,y)); m=bez((735,y),(775,y),(770,mid),(805,mid)); e=bez((805,mid),(850,mid),(850,o),(900,o))
        return lane(y)+f'C850 {mid} 850 {o} 900 {o}H960',a,a+520+m,a+520+m+e+60
    k=0
    for c,times in(('b',[i+.0 for i in range(T)]),('g',[i+.5 for i in range(T)])):
        for t in times:
            o=outs[k%3]; k+=1; d,a,M,tot=geo(Y[c],o)
            # normalise so the merge point is reached exactly on the beat
            s=(t-M/v)%T; mv.append(mover(T,d,[(s,0),(s+tot/v,1)],use(c)))
    # logs arrive in one burst, wait ahead of L3, leave in the gaps
    N=4; block=f'<rect x="-11" y="-11" width="22" height="22" rx="5" fill="{AMBER}" opacity=".95"/>'
    d0,a,M,_=geo(Y['a'],250); hold=a+(592-215); gap=28
    rel=[2.25+.75*i for i in range(N)]   # merge times, moved into gaps below
    rel=[2.25,3.25,4.25,5.25,6.25,7.25]
    leave=[r-(M-hold)/v for r in rel]; 
    for i in range(N):
        d,_,_,tot=geo(Y['a'],outs[i%3]); st=leave[0]-2.6+i*.16
        pos=lambda q:hold-gap*q
        fr=[(st,0),(st+pos(i)/v,pos(i))]
        for j in range(i): 
            if leave[j]>fr[-1][0]: fr+= [(leave[j],fr[-1][1]),(leave[j]+.22,pos(i-j-1))]
        fr+=[(leave[i],hold),(leave[i]+(tot-hold)/v,tot)]
        off=T if st<0 else 0
        mv.append(mover(T,d,[(t+off,p/tot) for t,p in fr],block,False))
    # names that are not on the allow list stop at L7
    dp=f'M92 {mid}C150 {mid} 150 {DROP} 215 {DROP}H236'
    for i in range(4):
        t=.7+2*i; mv.append(mover(T,dp,[(t,0),(t+.95,1)],'<circle r="5" fill="#7b8aa5"/>',False))
        mv.append(f'<circle cx="236" cy="{DROP}" fill="none" stroke="{RED}" stroke-width="2.5" r="5" opacity="0">'+anim('r',T,[(0,5),(t+.95,5),(t+1.4,24),(T,24)])+anim('opacity',T,[(0,0),(t+.94,0),(t+.95,1),(t+1.4,0),(T,0)])+'</circle>')
    b+=['<g class="mv">']+mv+['</g>']
    for x,n,vals in cols:
        b.append(f'<rect x="{x-52}" y="84" width="104" height="{H-84-22 if n=="L7" else 292}" rx="14" fill="#1b2a49" fill-opacity=".55" stroke="#47608f" stroke-width="1.5"/><text x="{x}" y="109" text-anchor="middle" font-size="22" font-weight="700">{n}</text><text x="{x}" y="133" text-anchor="middle" font-size="15" class="d">{dict(L7="Topic",L4="Port",L3="Priority")[n]}</text>')
        for c,t in vals.items(): b.append(f'<rect x="{x-44}" y="{Y[c]-15}" width="88" height="30" rx="9" fill="#0d1526" stroke="{col[c]}" stroke-width="1.5"/><text x="{x}" y="{Y[c]+5}" text-anchor="middle" class="m" font-size="15" style="fill:{col[c]}">{t}</text>')
    b.append(f'<rect x="192" y="{DROP-15}" width="88" height="30" rx="9" fill="#0d1526" stroke="{RED}" stroke-width="1.5"/><text x="236" y="{DROP+5}" text-anchor="middle" class="m" font-size="15" style="fill:{RED}">/debug</text>')
    b.append(f'<circle cx="62" cy="{mid}" r="38" fill="#0d1526" stroke="#dbe6f8" stroke-width="3"/><text x="62" y="{mid+6}" text-anchor="middle" font-size="16" font-weight="700">ROS 2</text>')
    b.append(f'<circle cx="805" cy="{mid}" r="7" fill="#dbe6f8"/>')
    for y,n in zip(outs,('Wired','Wi-Fi','Mesh')): b.append(f'<text x="918" y="{y-14}" text-anchor="middle" font-size="14" class="d">{n}</text>')
    b.append('<g class="still">'+''.join(f'<circle cx="{x}" cy="{Y[c]}" r="5" fill="{col[c]}"/>' for c,xs in(('b',(340,550,720)),('g',(330,540)),('a',(560,585))) for x in xs)+'</g>')
    b.append(legend(620,DROP,'bgax'))
    return doc(960,H,'Commands first','ROS 2 messages are sorted by topic at layer 7, given their own port at layer 4 and a DSCP mark at layer 3. Commands pass while a burst of logs waits. A topic that is not allowed stops at layer 7.',b)

# 3 ---- failover
def failover():
    T,mid=14,232; A,B=4.,10.; L=[('Wired',142),('Wi-Fi',232),('Mesh',322)]; X=480; dur=1.9
    b=['<text x="480" y="56" text-anchor="middle" font-size="28" font-weight="700">Lose a link. Keep going.</text>']
    for n,y in L:
        p=f'<path d="{link(y,mid)}" fill="none" stroke="#2d4066" stroke-width="2"/>{label(y,n)}'
        if n=='Wi-Fi':
            r=f'<path d="{link(y,mid)}" fill="none" stroke="{RED}" stroke-width="2.5" stroke-dasharray="5 9"/><rect x="{X-22}" y="{y-22}" width="44" height="44" rx="22" fill="#0d1526"/><path d="M{X-9} {y-9}L{X+9} {y+9}M{X+9} {y-9}L{X-9} {y+9}" stroke="{RED}" stroke-width="5" stroke-linecap="round"/>'
            b.append(f'<g>{p}{anim("opacity",T,[(0,1),(A,1),(A+.1,0),(B,0),(B+.3,1),(T,1)])}</g><g class="mv" opacity="0">{r}{fade(T,A,B,r=.12)}</g>')
        else: b.append(p)
    b.append('<g class="mv">')
    boom=[]; n=0; step=.2; i=0; t=0
    def send(t,c,kinds):
        nonlocal n
        n+=1; k=kinds[n%len(kinds)]; return k
    for c,path,step,ph in(('g',link,.25,0),('b',rlink,.4,.13)):
        q=[ph+j*step for j in range(round(T/step))]
        extra=[]
        for t in q:
            up=not(A-.0<=t<B)
            k=send(t,c,[0,1,2] if up else [0,2]); y=L[k][1]; d=path(y,mid)
            if k==1 and t<A<t+dur:        # in flight when the link is cut: resent on another link
                b.append(mover(T,d,[(t,0),(A,(A-t)/dur)],use(c))); extra.append((A+.15+.09*len(extra),c))
            else: b.append(mover(T,d,[(t,0),(t+dur,1)],use(c)))
        for j,(t,c) in enumerate(extra): b.append(mover(T,path(L[0 if j%2 else 2][1],mid),[(t,0),(t+dur,1)],use(c)))
    b.append('</g>')
    # cut: shock ring; heal: green sweep
    for t,c in((A,RED),(B,GREEN)):
        b.append(f'<circle class="mv" cx="{X}" cy="{mid}" r="8" fill="none" stroke="{c}" stroke-width="4" opacity="0">'+anim('r',T,[(0,8),(t,8),(t+.8,95),(T,95)])+anim('opacity',T,[(0,0),(t-.01,0),(t,.9),(t+.8,0),(T,0)])+'</circle>')
    b+=[still([L[0][1],L[2][1]],mid),robot(108,mid),desk(852,mid)]
    b.append(legend(480,358))
    # delivery trace: flat through the cut
    x0,x1,yb=168,792,430; sx=lambda t:x0+(x1-x0)*t/T
    b.append(f'<rect x="{sx(A):.0f}" y="380" width="{sx(B)-sx(A):.0f}" height="56" rx="6" fill="{RED}" opacity=".16"/><path d="M{x0} {yb+6}H{x1}" stroke="#2d4066" stroke-width="2"/>')
    pts=[(x0+i*(x1-x0)/104,394+1.6*math.sin(i*1.7)+1.2*math.sin(i*.63)) for i in range(105)]
    dd='M'+'L'.join(f'{x:.1f} {y:.1f}' for x,y in pts)
    b.append(f'<path d="{dd}" fill="none" stroke="{GREEN}" stroke-width="3.5" stroke-linejoin="round" pathLength="1" stroke-dasharray="1 1"><animate attributeName="stroke-dashoffset" dur="{T}s" repeatCount="indefinite" values="1;0"/></path>')
    b.append(f'<text x="852" y="414" text-anchor="middle" font-size="30" font-weight="700" style="fill:{GREEN}">99.7%</text><text x="852" y="436" text-anchor="middle" font-size="14" class="d">delivered</text>'
             f'<text x="{(sx(A)+sx(B))/2:.0f}" y="425" text-anchor="middle" font-size="14" style="fill:#ff9aa4">12 s cut</text>')
    return doc(960,470,'Lose a link. Keep going.','The Wi-Fi link is cut. Packets in flight are resent over the wired and mesh links, delivery stays flat, and Wi-Fi rejoins. 99.7 percent of messages were delivered in a test with a 12 second cut.',b)

# 4 ---- roles
def roles():
    H=300; b=[]; cy=140; rob=[(770,70),(770,150),(770,230)]
    def s(sc,x,y,g): return f'<g transform="translate({x} {y}) scale({sc})">{g}</g>'
    P=[f'M330 {cy}C500 {cy} 520 {y} 690 {y}' for _,y in rob]; Q=[f'M690 {y}C520 {y} 500 {cy} 330 {cy}' for _,y in rob]
    for d in P: b.append(f'<path d="{d}" fill="none" stroke="#2d4066" stroke-width="2"/>')
    b.append('<g class="mv">')
    for k in range(3):
        for i in range(3): b.append(mover(6,P[k],[((i*2+k*.66)%6,0),((i*2+k*.66)%6+1.7,1)],use('b')))
        for i in range(4): b.append(mover(6,Q[k],[((i*1.5+k*.5+.3)%6,0),((i*1.5+k*.5+.3)%6+1.7,1)],use('g')))
    b.append('</g>')
    # operator at a desk
    b.append(f'<g fill="none" stroke="#dbe6f8" stroke-width="3.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="124" cy="92" r="17"/><path d="M96 178V146C96 128 108 118 124 118S150 126 156 138L190 154"/><path d="M84 178H300M104 178V212M282 178V212"/></g>'
      f'<g fill="none" stroke="{BLUE}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"><rect x="204" y="82" width="98" height="66" rx="8" fill="#0d1526"/><path d="M253 148V176M232 176H274"/><path d="M220 124L236 108L252 118L284 98"/></g>')
    for x,y in rob:
        b.append(s(.78,x,y-6,robot(0,0))+f'<g fill="none" stroke="{GREEN}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><rect x="{x-37}" y="{y-30}" width="25" height="18" rx="3" fill="#0d1526"/><path d="M{x-30} {y-21}H{x-19}"/></g>')
    b.append(f'<text x="195" y="262" text-anchor="middle" font-size="22" font-weight="700" style="fill:{BLUE}">Control PC</text>'
             f'<text x="882" y="146" text-anchor="middle" font-size="22" font-weight="700" style="fill:{GREEN}">Robot PC</text><text x="882" y="172" text-anchor="middle" font-size="16" class="d">1 to 32</text>')
    b.append(legend(500,268))
    return doc(960,H,'Control PC and robot PCs','The control PC is the computer an operator sits at. A robot PC is the computer on board each robot. One control PC connects to between 1 and 32 robots.',b)

# 5 ---- comparison with the RMW this one is built on
def compare():
    T=12; A,B=4.5,8.5; dur=1.9; H=540; b=[]; X=480
    GREY='<circle r="5" fill="#8b9bb4"/>'
    def cross(y): return f'<rect x="{X-18}" y="{y-18}" width="36" height="36" rx="18" fill="#0d1526"/><path d="M{X-7} {y-7}L{X+7} {y+7}M{X+7} {y-7}L{X-7} {y+7}" stroke="{RED}" stroke-width="4.5" stroke-linecap="round"/>'
    def wire(d,y,cut):
        w=f'<path d="{d}" fill="none" stroke="#2d4066" stroke-width="2"/>'
        if not cut: return w
        return f'<g>{w}{anim("opacity",T,[(0,1),(A,1),(A+.1,0),(B,0),(B+.3,1),(T,1)])}</g><g class="mv" opacity="0"><path d="{d}" fill="none" stroke="{RED}" stroke-width="2.5" stroke-dasharray="5 9"/>{cross(y)}{fade(T,A,B,r=.12)}</g>'
    y1=130; m=375; ys=[300,375,450]
    b.append(f'<text x="40" y="44" class="m" font-size="21" font-weight="700" style="fill:#a9b8d0">rmw_zenoh</text><text x="164" y="44" font-size="16" class="d">default settings</text>')
    b.append(f'<path d="M40 222H920" stroke="#2d4066" stroke-width="1.5"/><text x="40" y="262" class="m" font-size="21" font-weight="700">rmw_multipath_cpp</text>')
    one=f'M{X0} {y1}H{X1}'
    b.append(wire(one,y1,True))
    for y in ys: b.append(wire(link(y,m),y,y==m))
    b.append('<g class="mv">')
    seq=['g','b','x','g','a']; cut=lambda t:A<=t<B
    n=round(T/.3)
    for i in range(n):
        t=i*T/n; c=seq[i%5]; sh=GREY if c=='x' else box(AMBER,16) if c=='a' else use(c)
        if not cut(t):
            b.append(mover(T,f'M{X1} {y1}H{X0}' if c=='b' else one,[(t,0),(A,(A-t)/dur)] if t<A<t+dur else [(t,0),(t+dur,1)],sh))
        if c=='x':   # stopped at the sender
            b.append(mover(T,f'M{X0-6} {m+52}H{X0+34}',[(t,0),(t+.5,1)],GREY,False))
            u=(t+.5)%T
            if u+.45<T: b.append(f'<circle cx="{X0+34}" cy="{m+52}" fill="none" stroke="{RED}" stroke-width="2.5" r="5" opacity="0">'+anim('r',T,[(0,5),(u,5),(u+.45,18),(T,18)])+anim('opacity',T,[(0,0),(max(u-.01,0),0),(u,1),(u+.45,0),(T,0)])+'</circle>')
            continue
        k=(i%3) if not cut(t) else (0,2)[i%2]
        way=rlink if c=='b' else link; d=way(ys[k],m)
        if k==1 and t<A<t+dur:
            b.append(mover(T,d,[(t,0),(A,(A-t)/dur)],sh)); q=A+.12+.1*(i%4); b.append(mover(T,way(ys[(0,2)[i%2]],m),[(q,0),(q+dur,1)],sh))
        else: b.append(mover(T,d,[(t,0),(t+dur,1)],sh))
    b.append('</g>')
    b.append(f'<path d="M{X0+36} {m+36}V{m+68}" stroke="{RED}" stroke-width="4" stroke-linecap="round"/>')
    for y in(y1,m): b+=[robot(108,y),desk(852,y)]
    b.append(legend(480,509,'bgax'))
    b.append(still([y1,*ys],m))
    return doc(960,H,'rmw_zenoh with default settings and rmw_multipath_cpp','Top: rmw_zenoh with default settings sends everything over one link and stops while it is cut. Bottom: rmw_multipath_cpp stops a topic that is not allowed at the sender and keeps the rest flowing over the other links.',b)
for n,fn in(('hero',hero),('priority',priority),('failover',failover),('roles',roles),('compare',compare)): (OUT/f'{n}.svg').write_text(fn())
