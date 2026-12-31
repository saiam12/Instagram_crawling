"""Small CPU mesh renderer for volumetric, articulated shooting mannequins."""
from functools import lru_cache
import math


@lru_cache(maxsize=16)
def _unit_ellipsoid_template(rings: int, segments: int):
    unit_coords = []
    triangles = []
    for j in range(rings + 1):
        latitude = math.pi * j / rings
        sin_lat = math.sin(latitude)
        cos_lat = math.cos(latitude)
        for k in range(segments):
            angle = 2 * math.pi * k / segments
            unit_coords.append((sin_lat * math.cos(angle), cos_lat, sin_lat * math.sin(angle)))
    for j in range(rings):
        for k in range(segments):
            a = j * segments + k
            b = j * segments + (k + 1) % segments
            triangles.extend(((a, b, a + segments), (b, b + segments, a + segments)))
    return tuple(unit_coords), tuple(triangles)


_TORSO_RINGS = (
    (.195, .048, .047), (.225, .117, .072), (.252, .146, .084), (.315, .138, .089),
    (.402, .119, .080), (.475, .122, .077), (.527, .132, .082), (.557, .126, .078),
)


@lru_cache(maxsize=1)
def _torso_mesh_template():
    vertices = []
    triangles = []
    segments = 24
    cos_sin = [(math.cos(2 * math.pi * k / segments), math.sin(2 * math.pi * k / segments)) for k in range(segments)]
    for y, rx, rz in _TORSO_RINGS:
        for ca, sa in cos_sin:
            vertices.append((rx * ca, y, rz * sa))
    for j in range(len(_TORSO_RINGS) - 1):
        for k in range(segments):
            a = j * segments + k
            b = j * segments + (k + 1) % segments
            triangles.extend(((a, b, a + segments), (b, b + segments, a + segments)))
    return tuple(vertices), tuple(triangles)


def draw_solid_object(pen, origin, scale, kind, projector=None):
    """Render a solid camera or product with visible front, side and top faces."""
    yaw,pitch=-.55,-.25
    def project(p):
        if projector is not None:
            return projector(p)
        x,y,z=p
        x,z=x*math.cos(yaw)+z*math.sin(yaw),-x*math.sin(yaw)+z*math.cos(yaw)
        return (origin[0]+x*scale,origin[1]+(y*math.cos(pitch)-z*math.sin(pitch))*scale,z)
    faces=[]
    def box(center,size,color):
        vertices=[project((center[0]+x*size[0]/2,center[1]+y*size[1]/2,center[2]+z*size[2]/2))
            for x,y,z in ((-1,-1,-1),(1,-1,-1),(1,1,-1),(-1,1,-1),(-1,-1,1),(1,-1,1),(1,1,1),(-1,1,1))]
        for ids,shade in (((0,1,2,3),.65),((4,7,6,5),1),((0,4,5,1),1.15),((3,2,6,7),.6),((0,3,7,4),.72),((1,5,6,2),.82)):
            pts=[vertices[i] for i in ids]
            faces.append((sum(p[2] for p in pts)/4,[p[:2] for p in pts],tuple(min(255,round(c*shade)) for c in color)))
    if kind in ('camera','camera_body'):
        if kind=='camera':
            for end in ((-.38,.85,-.25),(.38,.85,-.25),(0,.85,.35)):
                a,b=project((0,.05,0)),project(end)
                pen.line((a[:2],b[:2]),fill='#3c505d',width=5)
                pen.line(((a[0]-1,a[1]),(b[0]-1,b[1])),fill='#91a8b3',width=2)
        box((0,-.12,0),(.65,.40,.35),(87,116,133))
        box((0,-.12,.30),(.27,.26,.30),(44,65,81))
        box((-.16,-.36,0),(.22,.10,.22),(113,138,152))
    else:
        box((0,0,0),(.72,.9,.32),(105,176,172))
    for _,points,color in sorted(faces,key=lambda f:f[0]):
        pen.polygon(points,fill=color)


def draw_mannequin(pen, origin, scales, yaw, pitch, pose, progress, mirror=False, *, projector=None, hide_face=False):
    """Rotate solid meshes, retaining physical depth even in a side view."""
    faces=[]
    cloth=(104,126,112); skin=(222,173,141); trousers=(70,73,79)
    cy,sy=math.cos(yaw),math.sin(yaw)
    cp,sp=math.cos(pitch),math.sin(pitch)

    def transform(p):
        x,y,z=p
        x,z=x*cy+z*sy,-x*sy+z*cy
        return x,y*cp-z*sp,y*sp+z*cp

    def mesh(vertices, triangles, color, center):
        if projector is None:
            rotated=[transform(p) for p in vertices]
            screen=[(origin[0]+x*scales[0],origin[1]+y*scales[1],z) for x,y,z in rotated]
        else:
            screen=[projector(p) for p in vertices]
        for ids in triangles:
            points=[vertices[i] for i in ids]
            a,b,c=points
            u=[b[i]-a[i] for i in range(3)]; v=[c[i]-a[i] for i in range(3)]
            normal=(u[1]*v[2]-u[2]*v[1],u[2]*v[0]-u[0]*v[2],u[0]*v[1]-u[1]*v[0])
            middle=tuple(sum(p[i] for p in points)/3 for i in range(3))
            if sum(normal[i]*(middle[i]-center[i]) for i in range(3))<0:
                normal=tuple(-n for n in normal)
            normal=transform(normal)
            length=math.sqrt(sum(n*n for n in normal)) or 1
            light=max(0,sum(n*q for n,q in zip(normal,(-.45,-.55,.70)))/length)
            shade=.65+.40*light
            fill=tuple(min(255,round(c*shade+8*light**12)) for c in color)
            projected=[screen[i] for i in ids]
            if projector is not None and any(p[2]>=-.05 for p in projected):
                continue
            faces.append((sum(p[2] for p in projected)/3,[p[:2] for p in projected],fill))

    def ellipsoid(center, radii, color, direction=None, *, rings=6, segments=12):
        # Optional local Y axis aligns the volume between articulated joints.
        axis=direction or (0,1,0)
        length=math.sqrt(sum(v*v for v in axis)); axis=tuple(v/length for v in axis)
        seed=(1,0,0) if abs(axis[0])<.8 else (0,0,1)
        dot=sum(seed[i]*axis[i] for i in range(3))
        right=tuple(seed[i]-axis[i]*dot for i in range(3))
        length=math.sqrt(sum(v*v for v in right)); right=tuple(v/length for v in right)
        front=(right[1]*axis[2]-right[2]*axis[1],right[2]*axis[0]-right[0]*axis[2],right[0]*axis[1]-right[1]*axis[0])
        unit_coords, triangles = _unit_ellipsoid_template(rings, segments)
        rx, ry, rz = radii
        cx, cy_c, cz = center
        r0, r1, r2 = right
        a0, a1, a2 = axis
        f0, f1, f2 = front
        vertices = [
            (
                cx + r0 * (rx * ux) + a0 * (ry * uy) + f0 * (rz * uz),
                cy_c + r1 * (rx * ux) + a1 * (ry * uy) + f1 * (rz * uz),
                cz + r2 * (rx * ux) + a2 * (ry * uy) + f2 * (rz * uz),
            )
            for ux, uy, uz in unit_coords
        ]
        mesh(vertices,triangles,color,center)

    def limb(a,b,radius,color):
        direction=tuple(b[i]-a[i] for i in range(3))
        length=math.sqrt(sum(v*v for v in direction))
        if length:
            ellipsoid(tuple((a[i]+b[i])/2 for i in range(3)),(radius,length/2+radius*.4,radius),color,direction,
                rings=4 if radius<.016 else 6,segments=8 if radius<.016 else 12)

    def garment_limb(joints, radii, color):
        vertices=[]
        triangles=[]
        segments=16
        for index,(x,y,z) in enumerate(joints):
            a=joints[max(0,index-1)]
            b=joints[min(len(joints)-1,index+1)]
            dx,dy,dz=(end-start for start,end in zip(a,b))
            length=math.sqrt(dx*dx+dy*dy+dz*dz) or 1
            roll=math.hypot(dx,dy) or 1
            right=(dy/roll,-dx/roll,0)
            back=(dz*dx/(length*roll),dz*dy/(length*roll),-roll/length)
            for side in range(segments):
                angle=side*math.tau/segments
                u=radii[index]*math.cos(angle)
                v=radii[index]*math.sin(angle)*.90
                vertices.append(tuple(base+u*r+v*d for base,r,d in zip((x,y,z),right,back)))
                if index:
                    k=(index-1)*segments+side
                    n=(index-1)*segments+(side+1)%segments
                    triangles.extend(((k,n,k+segments),(n,n+segments,k+segments)))
        center=tuple(sum(p[axis] for p in joints)/len(joints) for axis in range(3))
        mesh(vertices,triangles,color,center)

    # Extra cross-sections keep the shoulder, waist and jacket hem distinct.
    rings = _TORSO_RINGS
    torso_vertices, torso_triangles = _torso_mesh_template()
    mesh(torso_vertices, torso_triangles, cloth, (0, .37, 0))
    ellipsoid((0,.174,0),(.034,.038,.035),skin)
    if not hide_face:
        head_yaw=pose.get('head_turn',0)
        ch,sh=math.cos(head_yaw),math.sin(head_yaw)
        def head(x,y,z):
            return x*ch+z*sh,y,-x*sh+z*ch
        hair=(43,38,35)
        ellipsoid(head(0,.081,.001),(.054,.076,.057),skin)
        ellipsoid(head(0,.126,.015),(.043,.032,.043),skin)
        ellipsoid(head(0,.038,-.011),(.058,.044,.059),hair)
        ellipsoid(head(0,.060,-.033),(.052,.053,.038),hair)
        ellipsoid(head(0,.100,.056),(.010,.015,.012),skin)
        limb(head(-.015,.124,.055),head(.015,.124,.055),.0025,(153,98,84))
        for side in (-1,1):
            x=side*.023
            ellipsoid(head(side*.052,.098,0),(.010,.018,.011),skin)
            limb(head(x-.009,.080,.052),head(x+.009,.080,.052),.0038,(65,47,39))
            gaze=pose.get('eye_shift',(0,0))
            ellipsoid(head(x+gaze[0],.088+gaze[1],.052),(.005,.0035,.004),(53,38,33),rings=4,segments=8)
    ellipsoid((0,.57,0),(.113,.064,.071),trousers)
    phase=progress*math.tau*2
    walking=pose['gesture']=='walk'
    for side in (-1,1):
        hip=(side*.06,.56,0)
        stride=side*math.sin(phase) if walking else 0
        lift=max(0,side*math.cos(phase))*.047 if walking else 0
        knee=(side*.063,.77-lift*.55,stride*.053+lift*.8)
        ankle=(side*.068,.978-lift,stride*.115)
        calf=tuple(.56*a+.44*b for a,b in zip(knee,ankle))
        garment_limb((hip,knee,calf,ankle),(.050,.042,.044,.033),trousers)
        shoe=(ankle[0],1.001-lift,ankle[2]+.028)
        ellipsoid(shoe,(.037,.023,.068),(42,45,45))
        ellipsoid((shoe[0],shoe[1]+.017,shoe[2]),(.037,.010,.066),(161,153,132))
        hand=pose['left'] if side<0 else pose['right']
        shoulder=(side*.139,.252,0)
        wrist=(hand[0],hand[1],-.08*stride if walking else .114 if hand[1]<.46 else .044)
        arm=tuple(b-a for a,b in zip(shoulder,wrist))
        length=math.sqrt(sum(v*v for v in arm)) or 1
        outward=(side,.24,-.4)
        along=sum(v*b for v,b in zip(arm,outward))/length**2
        bend=tuple(b-v*along for v,b in zip(arm,outward))
        bend_length=math.sqrt(sum(v*v for v in bend)) or 1
        flex=math.sqrt(max(0,.142**2-(length/2)**2))
        elbow=tuple((a+b)/2+flex*v/bend_length for a,b,v in zip(shoulder,wrist,bend))
        upper=tuple(.65*a+.35*b for a,b in zip(shoulder,elbow))
        cuff=tuple(.15*a+.85*b for a,b in zip(elbow,wrist))
        garment_limb((shoulder,upper,elbow,cuff,wrist),(.026,.046,.037,.029,.025),cloth)
        forearm=tuple(a-b for a,b in zip(wrist,elbow))
        forearm_length=math.sqrt(sum(v*v for v in forearm)) or 1
        fingers=tuple(a+.035*v/forearm_length for a,v in zip(wrist,forearm))
        limb(wrist,fingers,.014,skin)
        thumb=(fingers[0]-side*.014,fingers[1]-.004,fingers[2]+.006)
        limb(wrist,thumb,.008,skin)
    # Surface details share the jacket depth so they occlude naturally on turns.
    for a,b in zip(rings,rings[1:]):
        limb((0,a[0],a[2]+.002),(0,b[0],b[2]+.002),.0025,(58,70,62))
    pull_y=pose['right'][1] if pose['gesture']=='zip_up' else .30
    ellipsoid((0,pull_y,.091),(.007,.012,.004),(179,176,161),rings=4,segments=8)
    for side in (-1,1):
        limb((side*.023,.208,.049),(side*.059,.261,.078),.010,(124,144,130))
        limb((side*.066,.434,.068),(side*.096,.492,.056),.004,(60,79,66))
    if mirror:
        x,y=pose['left']; z=.145
        vertices=[(x+dx,y+dy,z+dz) for dx,dy,dz in
            ((-.027,-.047,-.009),(.027,-.047,-.009),(.027,.047,-.009),(-.027,.047,-.009),
             (-.027,-.047,.009),(.027,-.047,.009),(.027,.047,.009),(-.027,.047,.009))]
        mesh(vertices,[(0,1,2),(0,2,3),(4,6,5),(4,7,6),(0,4,5),(0,5,1),
            (1,5,6),(1,6,2),(2,6,7),(2,7,3),(3,7,4),(3,4,0)],(110,120,130),(x,y,z))
    for _,points,color in sorted(faces,key=lambda f:f[0]):
        pen.polygon(points,fill=color)
