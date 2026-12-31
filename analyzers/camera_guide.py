"""A shared 3D scene for camera, subject, aim point and dashed view frustum."""
import math
from PIL import Image, ImageDraw
from mannequin import draw_mannequin, draw_solid_object
from scene_directions import AIM_HEIGHT, actor_yaw, camera_pitch


def cross(a,b):
    return (a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0])


def dot(a,b):
    return sum(x*y for x,y in zip(a,b))


def zoom_factor(movement, progress):
    return 1+.25*progress if movement=='zoom_in' else 1.25-.25*progress if movement=='zoom_out' else 1


def camera_geometry(framing, top, span, subject_x=.65, progress=0):
    mid=top+span/2
    aim=AIM_HEIGHT.get(framing.get('aim_target'),framing.get('aim_height',max(.05,min(1.05,mid))))
    anchor=(subject_x,aim,.1)
    pitch=camera_pitch(framing)
    if pitch is None:
        pitch={'high_angle':25,'low_angle':-20,'overhead':90}.get(framing['angle'],0)
    inclination=math.radians(pitch)
    bearing=-math.pi/2 if framing['angle']=='side' else 0
    direction=(math.sin(bearing),0,math.cos(bearing))
    stage_right=(direction[2],0,-direction[0])
    movement=framing['movement']
    stage_span=span*zoom_factor(movement,progress)
    rise=-math.sin(inclination)
    distance=min(1.25,max(.12,(1.005-aim)/rise)) if rise>0 else 1.25
    horizontal=math.cos(inclination)
    camera=tuple(anchor[i]+distance*delta for i,delta in enumerate(
        (horizontal*direction[0],-math.sin(inclination),horizontal*direction[2])))
    ratio={'portrait':9/16,'square':1,'landscape':16/9}[framing['aspect']]
    sweep={'pan_left':-1,'pan_right':1}.get(movement,0)
    heading=bearing-sweep*(progress-.5)*math.atan(stage_span*ratio*.35/distance)
    forward=(-math.sin(heading)*horizontal,math.sin(inclination),-math.cos(heading)*horizontal)
    right=(math.cos(heading),0,-math.sin(heading))
    up=cross(forward,right)
    target=(camera[0]+forward[0]*distance,aim,camera[2]+forward[2]*distance)
    # The observed aim and the crop center can differ, for example when aiming
    # at the chest in a full-body shot. Keep that offset in both displays.
    def projected_height(y, bearing_offset):
        delta=(anchor[0]-camera[0],y-camera[1],anchor[2]-camera[2])
        depth=distance*bearing_offset+(y-aim)*math.sin(inclination)
        return dot(delta,up)*distance/max(.06,depth)
    heading_offset=(1-math.cos(heading-bearing))*horizontal**2
    high,low=(projected_height(y,1-heading_offset) for y in (top,top+span))
    height=max(abs(high-low),span*.40)
    stage_height=max(abs(projected_height(mid-stage_span/2,1)-projected_height(mid+stage_span/2,1)),stage_span*.40)
    offset=(high+low)/2
    width=height*ratio
    corners=[tuple(target[i]+right[i]*sx*width/2+up[i]*(offset+sy*height/2) for i in range(3))
        for sx,sy in ((-1,-1),(1,-1),(1,1),(-1,1))]
    lens=tuple(camera[i]+forward[i]*.10 for i in range(3))
    return {'camera':camera,'target':target,'forward':forward,'right':right,'up':up,'corners':corners,'lens':lens,
        'distance':distance,'width':width,'height':height,'offset':offset,'bearing':bearing,'inclination':inclination,
        'stage_right':stage_right,'stage_forward':direction,'stage_width':stage_height*ratio}


def project_capture(geometry, point):
    delta=tuple(a-b for a,b in zip(point,geometry['camera']))
    depth=dot(delta,geometry['forward'])
    scale=geometry['distance']/max(.05,depth)
    x=dot(delta,geometry['right'])*scale/geometry['width']+.5
    y=.5-(dot(delta,geometry['up'])*scale-geometry['offset'])/geometry['height']
    return x,y,-depth


def actor_position(geometry, actor, progress):
    x=actor['x']+(actor['end_x']-actor['x'])*progress-.5
    depth=actor['y']+(actor['end_y']-actor['y'])*progress-.5
    return tuple(base+x*geometry['stage_width']*right+depth*.22*toward
        for base,right,toward in zip((.65,0,.1),geometry['stage_right'],geometry['stage_forward']))


def draw_camera_guide(image, scene, progress, font, framing, top, span, pose, geometry=None):
    layer=Image.new('RGB',(490,235),'#e8eff2'); pen=ImageDraw.Draw(layer)
    geometry=geometry or camera_geometry(framing,top,span,progress=progress)
    positions=[actor_position(geometry,actor,progress) for actor in scene['actors']]
    view_yaw=.65; view_pitch=.23
    def rotate(p):
        x,y,z=p
        x,z=x*math.cos(view_yaw)+z*math.sin(view_yaw),-x*math.sin(view_yaw)+z*math.cos(view_yaw)
        return (x,y*math.cos(view_pitch)-z*math.sin(view_pitch),z)
    camera=geometry['camera']
    overhead=abs(geometry['inclination'])>=math.radians(75) and geometry['inclination']>0
    stand=(camera[0]-.52,camera[1],camera[2]+.28) if overhead else camera
    feet=[(stand[0]+dx,1.026,stand[2]+dz) for dx,dz in ((-.18,-.12),(.18,-.12),(0,.18))]
    floor_points=((-1.05,1.026,-.35),(1.4,1.026,-.35),(1.4,1.026,1.4),(-1.05,1.026,1.4))
    points=[rotate(p) for p in (*floor_points,camera,stand,*feet,*geometry['corners'],
        *((x,y,z) for x,_,z in positions for y in (0,1.05)))]
    left,right=min(p[0] for p in points)-.1,max(p[0] for p in points)+.1
    high,low=min(p[1] for p in points)-.1,max(p[1] for p in points)+.1
    scale=min(125,460/(right-left),210/(low-high))
    origin=(245-(left+right)*scale/2,117-(high+low)*scale/2)
    def project(p):
        x,y,z=rotate(p)
        return (origin[0]+x*scale,origin[1]+y*scale,z)
    def dashed(a,b,color,width=1):
        a,b=project(a),project(b)
        distance=math.hypot(b[0]-a[0],b[1]-a[1])
        for start in range(0,max(1,math.ceil(distance)),10):
            t=start/max(1,distance); u=min(1,(start+5)/max(1,distance))
            pen.line((a[0]+(b[0]-a[0])*t,a[1]+(b[1]-a[1])*t,a[0]+(b[0]-a[0])*u,a[1]+(b[1]-a[1])*u),fill=color,width=width)
    # The floor, camera and mannequin use the same world-to-screen transform.
    floor=[project(p)[:2] for p in floor_points]
    pen.polygon(floor,fill='#d9e4e8')
    for x in (-.75,0,.75): pen.line((project((x,1.026,-.35))[:2],project((x,1.026,1.4))[:2]),fill='#bdced5')
    for corner in geometry['corners']: dashed(geometry['lens'],corner,'#80b3bb')
    for i,corner in enumerate(geometry['corners']): dashed(corner,geometry['corners'][(i+1)%4],'#428e9c')
    if scene['actors'] and framing.get('subject_kind','person')=='person':
        for i,actor in enumerate(scene['actors']):
            origin=project(positions[i])
            actor_pose=pose[i] if isinstance(pose,list) else pose
            yaw=math.radians(actor_yaw(actor))+actor_pose['turn']+geometry['bearing']+view_yaw
            draw_mannequin(pen,origin[:2],(scale,scale),yaw,view_pitch,actor_pose,progress,
                mirror=framing.get('layout_type')=='mirror_selfie',hide_face=framing.get('hide_face',False))
    else:
        draw_solid_object(pen,project(geometry['target'])[:2],55,'product')
    dashed(geometry['lens'],geometry['target'],'#b77b28',2)
    target=project(geometry['target'])
    pen.ellipse((target[0]-4,target[1]-4,target[0]+4,target[1]+4),fill='#d68b29',outline='white')
    label_width=pen.textlength('조준 지점',font=font)
    label_x=target[0]+8 if target[0]+8+label_width<490 else target[0]-8-label_width
    pen.text((label_x,target[1]-9),'조준 지점',font=font,fill='#8c5a13')
    for foot in feet:
        pen.line((project(stand)[:2],project(foot)[:2]),fill='#4e6979',width=3)
    if overhead:
        pen.line((project(stand)[:2],project(camera)[:2]),fill='#4e6979',width=3)
    def camera_project(p):
        # Camera local +Z is the optical axis and points exactly at the target.
        point=tuple(camera[i]+.22*(geometry['right'][i]*p[0]-geometry['up'][i]*(p[1]+.12)+geometry['forward'][i]*p[2]) for i in range(3))
        return project(point)
    draw_solid_object(pen,(0,0),1,'camera_body',projector=camera_project)
    image.paste(layer,(25,655))
    draw=ImageDraw.Draw(image)
    names={'high_angle':'위 → 아래','low_angle':'아래 → 위','eye_level':'대상 높이에서','side':'측면에서','overhead':'수직 위에서'}
    moves={'static':'고정','pan_left':'왼쪽 팬','pan_right':'오른쪽 팬','zoom_in':'줌 인','zoom_out':'줌 아웃'}
    viewpoint=framing.get('camera_viewpoint')
    label=viewpoint if viewpoint and viewpoint!='확인 불가' else names[framing['angle']]
    draw.text((30,624),f"카메라 배치 · {label} · {moves[framing['movement']]}",font=font,fill='#117d88')
    draw.text((30,900),'청록: 촬영 범위 · 주황: 렌즈 방향',font=font,fill='#446273')
    return geometry
