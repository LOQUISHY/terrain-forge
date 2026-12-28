# Terrain Forge -> Blender (Cycles)
# Wordt op de achtergrond gestart door bridge/server.ps1:
#   blender -b --factory-startup -P blender/render_scene.py -- <render-map>
# Leest <render-map>/scene.json, bouwt de scène en rendert naar <render-map>/result.png.
# Slaat ook <render-map>/scene.blend op, zodat je de scène in Blender kunt openen en verder kunt aanpassen.

import bpy, bmesh, sys, os, json, math, base64, random, urllib.request, traceback
import numpy as np
from mathutils import Vector, Quaternion, noise as mnoise

argv = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
JOB = os.path.abspath(argv[0]) if argv else os.getcwd()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, 'cache')
UA = {'User-Agent': 'TerrainForge/0.5 (Blender renderer)'}

# Poly Haven (CC0) texturen per grondlaag: (asset, tegelgrootte in scene-eenheden, box-projectie, reliëfdiepte)
LAYERS = {
    'grass':  ('aerial_grass_rock', 6.0, False, 0.06),
    'forest': ('forest_leaves_02', 1.6, False, 0.05),
    'sed':    ('aerial_rocks_02', 5.0, False, 0.16),
    'rock':   ('rock_face_03', 3.5, True, 0.35),   # kleinere tegel = meer detail; grof reliëf komt uit rock_relief
    'sand':   ('coast_sand_01', 3.0, False, 0.05), # grotere tegel tegen herhaling; iets meer korrelreliëf
    'snow':   ('snow_field_aerial', 8.0, False, 0.08),
}

# Kwaliteitsniveaus (komen uit de browser als S['quality']); waarden hier zijn de terugval.
QUALITY = {
    'test':   {'dicing': 2.5, 'tex': '1k', 'bounces': 6},
    'normal': {'dicing': 1.5, 'tex': '2k', 'bounces': 8},
    'high':   {'dicing': 1.0, 'tex': '2k', 'bounces': 12},
    # Ultra: 1.0 px is bij 4K al fijner dan 0.7 px bij 2560 px; 0.7 px bij 4K liep op 12 GB vol.
    'ultra':  {'dicing': 1.0, 'tex': '4k', 'bounces': 12},
}
Q = dict(QUALITY['high'])


def read_config():
    """Lokale instellingen uit bridge/config.json (bv. {"device": "CUDA"}); leeg als het ontbreekt."""
    try:
        with open(os.path.join(ROOT, 'bridge', 'config.json'), encoding='utf-8-sig') as f:
            return json.load(f) or {}
    except Exception:
        return {}
FALLBACK = {'grass': (0.17, 0.25, 0.07, 1), 'forest': (0.11, 0.10, 0.06, 1), 'sed': (0.40, 0.34, 0.25, 1),
            'rock': (0.40, 0.37, 0.33, 1), 'sand': (0.68, 0.60, 0.44, 1), 'snow': (0.92, 0.94, 0.98, 1)}


def progress(stage, pct):
    with open(os.path.join(JOB, 'progress.json'), 'w', encoding='utf-8') as f:
        json.dump({'stage': stage, 'pct': pct}, f)
    print(f'[TF] {pct:3d}% {stage}', flush=True)


def f32(b64):
    return np.frombuffer(base64.b64decode(b64), dtype=np.float32)


def B(v):
    """three.js (Y omhoog) -> Blender (Z omhoog)"""
    return Vector((v[0], -v[2], v[1]))


# ---------------------------------------------------------------- downloads (Poly Haven, met cache)
def download(url, path):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r, open(path + '.part', 'wb') as f:
        f.write(r.read())
    os.replace(path + '.part', path)
    return path


def ph_json(asset):
    p = os.path.join(CACHE, 'ph', asset + '.json')
    download(f'https://api.polyhaven.com/files/{asset}', p)
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def ph_tex(asset, res='2k'):
    out = {}
    try:
        j = ph_json(asset)
    except Exception as e:
        print('[TF] Poly Haven niet bereikbaar voor', asset, e)
        return out
    for key, short, fmts in (('Diffuse', 'diff', ('jpg',)), ('nor_gl', 'nor', ('jpg',)), ('Rough', 'rough', ('jpg',)),
                             ('Displacement', 'disp', ('png', 'jpg'))):
        try:
            entry = j[key].get(res) or j[key].get('2k')
            fmt = next(f for f in fmts if f in entry)
            url = entry[fmt]['url']
            out[short] = download(url, os.path.join(CACHE, 'textures', os.path.basename(url)))
        except Exception as e:
            print('[TF] textuur ontbreekt', asset, key, e, flush=True)
    return out


def ph_model(asset, res='1k'):
    j = ph_json(asset)
    g = j['gltf'][res]['gltf']
    d = os.path.join(CACHE, 'models', asset)
    main = download(g['url'], os.path.join(d, os.path.basename(g['url'])))
    for rel, info in (g.get('include') or {}).items():
        download(info['url'], os.path.join(d, rel))
    return main


# ---------------------------------------------------------------- node-hulpjes
def N(nt, typ, x=0, y=0, **props):
    n = nt.nodes.new(typ)
    n.location = (x, y)
    for k, v in props.items():
        setattr(n, k, v)
    return n


def live(socks):
    return [s for s in socks if getattr(s, 'enabled', True) and not getattr(s, 'is_unavailable', False)]


def put(nt, sock, v):
    if isinstance(v, bpy.types.NodeSocket):
        nt.links.new(v, sock)
    else:
        sock.default_value = v


def mix(nt, kind, fac, a, b, blend='MIX', x=0, y=0):
    n = N(nt, 'ShaderNodeMix', x, y)
    n.data_type = kind
    if kind == 'RGBA':
        n.blend_type = blend
    ins, outs = live(n.inputs), live(n.outputs)
    put(nt, ins[0], fac); put(nt, ins[1], a); put(nt, ins[2], b)
    return outs[0]


def math_node(nt, op, a, b=None, x=0, y=0, clamp=False):
    n = N(nt, 'ShaderNodeMath', x, y)
    n.operation = op
    n.use_clamp = clamp
    put(nt, n.inputs[0], a)
    if b is not None:
        put(nt, n.inputs[1], b)
    return n.outputs[0]


def principled_input(bsdf, *names):
    for nm in names:
        if nm in bsdf.inputs:
            return bsdf.inputs[nm]
    return None


# ---------------------------------------------------------------- terrein
def build_terrain(S):
    n, size, H = S['n'], S['size'], S['heightScale']
    h = f32(S['heights']).reshape(n, n)
    xs = (np.arange(n) / (n - 1) - 0.5) * size
    verts = np.zeros((n, n, 3), dtype=np.float32)
    verts[..., 0] = xs[None, :]
    verts[..., 1] = -xs[:, None]
    verts[..., 2] = h * H
    idx = np.arange(n * n, dtype=np.int32).reshape(n, n)
    a, b, c, d = idx[:-1, :-1], idx[:-1, 1:], idx[1:, 1:], idx[1:, :-1]
    quads = np.stack([a, d, c, b], axis=-1).reshape(-1, 4)
    me = bpy.data.meshes.new('Terrain')
    # snel opbouwen met foreach_set (ook bij 1024x1024 nog vlot)
    me.vertices.add(n * n)
    me.vertices.foreach_set('co', verts.ravel())
    me.loops.add(quads.size)
    me.loops.foreach_set('vertex_index', quads.ravel())
    me.polygons.add(len(quads))
    me.polygons.foreach_set('loop_start', np.arange(0, quads.size, 4, dtype=np.int32))
    me.update(calc_edges=True)
    me.validate()
    me.polygons.foreach_set('use_smooth', np.ones(len(me.polygons), dtype=bool))
    for name, b64 in S['masks'].items():
        at = me.attributes.new(name, 'FLOAT', 'POINT')
        at.data.foreach_set('value', f32(b64))
    ob = bpy.data.objects.new('Terrain', me)
    bpy.context.scene.collection.objects.link(ob)
    # Adaptieve onderverdeling: dichtbij de camera tot op pixelniveau verfijnd, ver weg grover.
    # Het fijne reliëf (rotsbrokken, steentjes, sneeuwkorst) komt uit echte displacement in het materiaal.
    sub = ob.modifiers.new('Detail', 'SUBSURF')
    sub.levels = 0
    sub.render_levels = 2
    try:
        sub.use_adaptive_subdivision = True
        sub.adaptive_space = 'PIXEL'
        sub.adaptive_pixel_size = Q['dicing']
        print(f"[TF] adaptieve onderverdeling aan ({Q['dicing']} px)", flush=True)
    except Exception as e:
        print('[TF] adaptieve onderverdeling niet beschikbaar:', e, flush=True)
    ob.data.materials.append(terrain_material(H, S['water']['level'] if S['water']['enabled'] else None))
    return ob


def rock_relief(nt, vec, k, x, y):
    """Rotsreliëf (werkt in shader- én Geometry Nodes-bomen, dus stenen kunnen het volgen):
    grove brokken (ruis) + gebroken blokken met bolle bovenkant (Voronoi, platgedrukt -> horizontale platen)
    + scheuren ertussen. Geeft (hoogte, scheur 0..1)."""
    crag = N(nt, 'ShaderNodeTexNoise', x, y)
    crag.inputs['Scale'].default_value = 0.45
    crag.inputs['Detail'].default_value = 10.0
    crag.inputs['Roughness'].default_value = 0.62
    if 'Distortion' in crag.inputs:
        crag.inputs['Distortion'].default_value = 0.4
    nt.links.new(vec, crag.inputs['Vector'])
    h = math_node(nt, 'MULTIPLY_ADD', crag.outputs['Fac'], 0.7 * k, x + 200, y)
    nt.nodes[-1].inputs[2].default_value = -0.35 * k
    sq = N(nt, 'ShaderNodeVectorMath', x, y - 250, operation='MULTIPLY')
    nt.links.new(vec, sq.inputs[0]); sq.inputs[1].default_value = (1.0, 1.0, 3.5)
    # licht verstoren zodat de blokranden niet kaarsrecht zijn
    wob = N(nt, 'ShaderNodeTexNoise', x, y - 450)
    wob.inputs['Scale'].default_value = 1.3; wob.inputs['Detail'].default_value = 3.0
    nt.links.new(vec, wob.inputs['Vector'])
    wv = N(nt, 'ShaderNodeVectorMath', x + 150, y - 450, operation='SCALE')
    nt.links.new(wob.outputs['Color'], wv.inputs[0]); wv.inputs['Scale'].default_value = 0.8
    sv = N(nt, 'ShaderNodeVectorMath', x + 300, y - 300, operation='ADD')
    nt.links.new(sq.outputs[0], sv.inputs[0]); nt.links.new(wv.outputs[0], sv.inputs[1])
    vo = N(nt, 'ShaderNodeTexVoronoi', x + 450, y - 250); vo.feature = 'F1'
    ve = N(nt, 'ShaderNodeTexVoronoi', x + 450, y - 500); ve.feature = 'DISTANCE_TO_EDGE'
    for v in (vo, ve):
        v.inputs['Scale'].default_value = 0.3        # grote blokken; 0.6 gaf 'krokodillenleer'
        v.inputs['Randomness'].default_value = 1.0
        nt.links.new(sv.outputs[0], v.inputs['Vector'])
    # per blok een eigen hoogte (uitstekende platen) + bolle bovenkant
    blk = math_node(nt, 'MULTIPLY_ADD', vo.outputs['Color'], 0.3 * k, x + 650, y - 200)
    nt.nodes[-1].inputs[2].default_value = -0.15 * k
    dome = math_node(nt, 'MULTIPLY_ADD', vo.outputs['Distance'], -0.2 * k, x + 650, y - 330)
    nt.nodes[-1].inputs[2].default_value = 0.07 * k
    cr = N(nt, 'ShaderNodeMapRange', x + 650, y - 500); cr.clamp = True
    cr.inputs['From Min'].default_value = 0.0; cr.inputs['From Max'].default_value = 0.025
    cr.inputs['To Min'].default_value = 1.0; cr.inputs['To Max'].default_value = 0.0
    nt.links.new(ve.outputs['Distance'], cr.inputs['Value'])
    # maar een deel van de blokranden is echt gescheurd (anders een regelmatig netwerk)
    cm = N(nt, 'ShaderNodeTexNoise', x + 450, y - 700)
    cm.inputs['Scale'].default_value = 0.7; cm.inputs['Detail'].default_value = 2.0
    nt.links.new(vec, cm.inputs['Vector'])
    cmr = N(nt, 'ShaderNodeMapRange', x + 650, y - 700); cmr.clamp = True
    cmr.inputs['From Min'].default_value = 0.52; cmr.inputs['From Max'].default_value = 0.64
    nt.links.new(cm.outputs['Fac'], cmr.inputs['Value'])
    crack = math_node(nt, 'MULTIPLY', cr.outputs['Result'], cmr.outputs['Result'], x + 800, y - 600)
    h = math_node(nt, 'ADD', h, blk, x + 850, y - 100)
    h = math_node(nt, 'ADD', h, dome, x + 950, y - 150)
    h = math_node(nt, 'ADD', h, math_node(nt, 'MULTIPLY', crack, -0.18 * k, x + 850, y - 500), x + 1050, y - 200)
    return h, crack


def terrain_material(H=30.0, water_lvl=None):
    mat = bpy.data.materials.new('TF_Terrain')
    mat.use_nodes = True
    try:
        mat.displacement_method = 'BOTH'   # echte displacement + bump voor het allerfijnste detail
    except Exception:
        try:
            mat.cycles.displacement_method = 'BOTH'
        except Exception:
            pass
    nt = mat.node_tree
    nt.nodes.clear()
    out = N(nt, 'ShaderNodeOutputMaterial', 1400, 0)
    bsdf = N(nt, 'ShaderNodeBsdfPrincipled', 1100, 0)
    nt.links.new(bsdf.outputs[0], out.inputs['Surface'])
    tc = N(nt, 'ShaderNodeTexCoord', -2200, 0)

    # Anti-herhaling: grootschalige ruis kiest per plek tussen twee schalen/draaiingen van dezelfde textuur.
    # Kost alleen extra texture lookups, geen extra geheugen (zelfde afbeelding).
    anti = N(nt, 'ShaderNodeTexNoise', -2200, 2600)
    anti.inputs['Scale'].default_value = 0.11
    anti.inputs['Detail'].default_value = 2.0
    nt.links.new(tc.outputs['Object'], anti.inputs['Vector'])
    anti_mr = N(nt, 'ShaderNodeMapRange', -2000, 2600); anti_mr.clamp = True
    anti_mr.inputs['From Min'].default_value = 0.44; anti_mr.inputs['From Max'].default_value = 0.56
    nt.links.new(anti.outputs['Fac'], anti_mr.inputs['Value'])
    anti_f = anti_mr.outputs['Result']

    def layer(key, y):
        asset, tile, box, depth = LAYERS[key]
        mp = N(nt, 'ShaderNodeMapping', -2000, y)
        mp.inputs['Scale'].default_value = (1 / tile, 1 / tile, 1 / tile)
        nt.links.new(tc.outputs['Object'], mp.inputs['Vector'])
        # tweede projectie: groter, gedraaid en verschoven
        mp2 = N(nt, 'ShaderNodeMapping', -2000, y - 300)
        mp2.inputs['Scale'].default_value = (1 / (tile * 1.85),) * 3
        mp2.inputs['Rotation'].default_value = (0, 0, 0.61)
        mp2.inputs['Location'].default_value = (0.37, 0.71, 0)
        nt.links.new(tc.outputs['Object'], mp2.inputs['Vector'])
        t = ph_tex(asset, Q['tex'])

        def img(path, noncolor, dy, mapping=mp):
            im = N(nt, 'ShaderNodeTexImage', -1750, y + dy)
            im.image = bpy.data.images.load(path, check_existing=True)
            if noncolor:
                im.image.colorspace_settings.name = 'Non-Color'
            if box:
                im.projection = 'BOX'
                im.projection_blend = 0.35
            nt.links.new(mapping.outputs['Vector'], im.inputs['Vector'])
            return im.outputs['Color']

        def dual(path, noncolor, dy, kind):
            a = img(path, noncolor, dy)
            b = img(path, noncolor, dy - 140, mp2)
            return mix(nt, kind, anti_f, a, b, x=-1500, y=y + dy)
        disp, h = 0.0, None
        if 'disp' in t:
            h = dual(t['disp'], True, -840, 'FLOAT')
            # hoogte rond 0: (disp - 0.5) * diepte
            disp = math_node(nt, 'MULTIPLY_ADD', h, depth, -1300, y - 840)
            nt.nodes[-1].inputs[2].default_value = -0.5 * depth
        col = dual(t['diff'], False, 0, 'RGBA') if 'diff' in t else FALLBACK[key]
        if key == 'rock' and 'diff' in t:
            # gesteentelagen: horizontale banden, licht verstoord, op steile rotswanden
            wv = N(nt, 'ShaderNodeTexWave', -1500, y + 250)
            wv.wave_type = 'BANDS'
            wv.bands_direction = 'Z'
            wv.inputs['Scale'].default_value = 1.6        # fijne lagen (~0.6 eenheid), geen grote ringen
            wv.inputs['Distortion'].default_value = 9.0
            wv.inputs['Detail'].default_value = 6.0
            if 'Detail Roughness' in wv.inputs:
                wv.inputs['Detail Roughness'].default_value = 0.7
            nt.links.new(tc.outputs['Object'], wv.inputs['Vector'])
            # alleen op steile wanden: normaal-Z 0.85 (vlak-ish) -> 0, 0.55 (steil) -> 1
            geo = N(nt, 'ShaderNodeNewGeometry', -1700, y + 450)
            sep = N(nt, 'ShaderNodeSeparateXYZ', -1550, y + 450)
            nt.links.new(geo.outputs['Normal'], sep.inputs[0])
            steep = N(nt, 'ShaderNodeMapRange', -1400, y + 450); steep.clamp = True
            steep.inputs['From Min'].default_value = 0.85; steep.inputs['From Max'].default_value = 0.55
            nt.links.new(sep.outputs['Z'], steep.inputs['Value'])
            st = N(nt, 'ShaderNodeMapRange', -1300, y + 250)
            st.inputs['To Min'].default_value = 0.9; st.inputs['To Max'].default_value = 1.05
            nt.links.new(wv.outputs['Fac'], st.inputs['Value'])
            amt = mix(nt, 'FLOAT', steep.outputs['Result'], 1.0, st.outputs['Result'], x=-1200, y=y + 350)
            vs = N(nt, 'ShaderNodeVectorMath', -1100, y + 150, operation='SCALE')
            put(nt, vs.inputs[0], col)
            nt.links.new(amt, vs.inputs['Scale'])
            col = vs.outputs['Vector']
        return {
            'col': col,
            'rough': dual(t['rough'], True, -280, 'FLOAT') if 'rough' in t else 0.9,
            'nor': img(t['nor'], True, -560) if 'nor' in t else (0.5, 0.5, 1.0, 1.0),
            'disp': disp,
            'h': h,
        }

    def height_blend(f, h, x, y, k=0.55):
        """Overgang volgt het reliëf van de textuur (stenen steken door gras/zand) i.p.v. een zachte waas."""
        if h is None:
            return f
        hb = math_node(nt, 'MULTIPLY_ADD', h, k, x, y)
        nt.nodes[-1].inputs[2].default_value = -0.5 * k
        s = math_node(nt, 'ADD', f, hb, x + 160, y)
        mr = N(nt, 'ShaderNodeMapRange', x + 320, y); mr.clamp = True
        mr.inputs['From Min'].default_value = 0.42; mr.inputs['From Max'].default_value = 0.58
        nt.links.new(s, mr.inputs['Value'])
        return mr.outputs['Result']

    def mask(name, x, y, scale=0.35, spread=0.3, lo=0.35, hi=0.65):
        at = N(nt, 'ShaderNodeAttribute', x, y)
        at.attribute_name = name
        nz = N(nt, 'ShaderNodeTexNoise', x, y - 180)
        nz.inputs['Scale'].default_value = scale
        nt.links.new(tc.outputs['Object'], nz.inputs['Vector'])
        v = math_node(nt, 'MULTIPLY_ADD', nz.outputs['Fac'], spread, x + 200, y - 100)
        nt.nodes[-1].inputs[2].default_value = -spread * 0.5
        v = math_node(nt, 'ADD', at.outputs['Fac'], v, x + 380, y)
        mr = N(nt, 'ShaderNodeMapRange', x + 560, y)
        mr.clamp = True
        mr.inputs['From Min'].default_value = lo
        mr.inputs['From Max'].default_value = hi
        nt.links.new(v, mr.inputs['Value'])
        return mr.outputs['Result']

    # Strand-overgang: band rond de waterlijn op wereldhoogte, dus óók op steile kusten altijd een strook
    # zand/kiezelstrand in plaats van gras of rots die hard het donkere water in duikt.
    shore = None
    if water_lvl is not None:
        sz = N(nt, 'ShaderNodeSeparateXYZ', -2200, 3200)
        nt.links.new(tc.outputs['Object'], sz.inputs[0])
        s_up = N(nt, 'ShaderNodeMapRange', -2000, 3300); s_up.clamp = True
        s_up.inputs['From Min'].default_value = water_lvl - 1.2; s_up.inputs['From Max'].default_value = water_lvl - 0.2
        nt.links.new(sz.outputs['Z'], s_up.inputs['Value'])
        # rafelige bovenrand: de hoogte verschuift per plek met ruis, anders een kaarsrechte hoogtelijn
        se = N(nt, 'ShaderNodeTexNoise', -2200, 2950)
        se.inputs['Scale'].default_value = 0.25; se.inputs['Detail'].default_value = 4.0
        nt.links.new(tc.outputs['Object'], se.inputs['Vector'])
        zoff = math_node(nt, 'MULTIPLY_ADD', se.outputs['Fac'], 1.6, -2000, 2950)
        nt.nodes[-1].inputs[2].default_value = -0.8
        zr = math_node(nt, 'ADD', sz.outputs['Z'], zoff, -1850, 3050)
        s_dn = N(nt, 'ShaderNodeMapRange', -1700, 3100); s_dn.clamp = True
        s_dn.inputs['From Min'].default_value = water_lvl + 0.5; s_dn.inputs['From Max'].default_value = water_lvl + 1.8
        s_dn.inputs['To Min'].default_value = 1.0; s_dn.inputs['To Max'].default_value = 0.0
        nt.links.new(zr, s_dn.inputs['Value'])
        shore = math_node(nt, 'MULTIPLY', s_up.outputs['Result'], s_dn.outputs['Result'], -1550, 3250)

    progress('Texturen laden (Poly Haven)', 12)
    g = layer('grass', 1600)
    col, rough, nor, disp = g['col'], g['rough'], g['nor'], g['disp']
    y = 900
    rock_f = None
    for key, m in (('forest', 'm_forest'), ('sed', 'm_sed'), ('rock', 'm_rock'), ('sand', 'm_sand'), ('snow', 'm_snow')):
        L = layer(key, y)
        f = height_blend(mask(m, -900, y), L['h'], -250, y + 150, -0.35 if key == 'snow' else 0.55)  # sneeuw vult eerst de holtes
        if key == 'sand' and shore is not None:
            f = math_node(nt, 'MAXIMUM', f, shore, -50, y + 150)   # bij de waterlijn altijd strand
        if key == 'rock':
            rock_f = f
        col = mix(nt, 'RGBA', f, col, L['col'], x=200, y=y)
        rough = mix(nt, 'FLOAT', f, rough, L['rough'], x=200, y=y - 200)
        nor = mix(nt, 'RGBA', f, nor, L['nor'], x=200, y=y - 400)
        disp = mix(nt, 'FLOAT', f, disp, L['disp'], x=200, y=y - 600)
        y -= 900

    # Grof reliëf bovenop de texturen: rotsbrokken op steile delen, zachte golving overal.
    global DISP_K
    k = DISP_K = H / 30.0
    crag_h, crack = rock_relief(nt, tc.outputs['Object'], k, -1200, -3800)
    if rock_f is not None:
        crag_h = math_node(nt, 'MULTIPLY', crag_h, rock_f, 0, -3800)
        crack = math_node(nt, 'MULTIPLY', crack, rock_f, 0, -3950)
    rip = N(nt, 'ShaderNodeTexNoise', -400, -4100)
    rip.inputs['Scale'].default_value = 1.8
    rip.inputs['Detail'].default_value = 6.0
    nt.links.new(tc.outputs['Object'], rip.inputs['Vector'])
    rip_h = math_node(nt, 'MULTIPLY_ADD', rip.outputs['Fac'], 0.16 * k, -200, -4100)
    nt.nodes[-1].inputs[2].default_value = -0.08 * k
    # Waar gras staat blijft de grond vlak (de plukjes zijn maar ~0.1 hoog en zouden anders wegzakken of zweven);
    # het detail daar komt uit normal maps en het gras zelf.
    gd = N(nt, 'ShaderNodeAttribute', 0, -4300); gd.attribute_name = 'grass_d'
    keep = math_node(nt, 'MULTIPLY_ADD', gd.outputs['Fac'], -0.92, 150, -4300)
    nt.nodes[-1].inputs[2].default_value = 1.0
    fine = math_node(nt, 'ADD', disp, rip_h, 200, -4050)
    fine = math_node(nt, 'MULTIPLY', fine, keep, 300, -4050)
    total = math_node(nt, 'ADD', fine, crag_h, 450, -3900)
    if shore is not None:
        # het strand is vlak: rotsbrokken en grove golving lopen niet tot in het water door
        damp = math_node(nt, 'MULTIPLY_ADD', shore, -0.85, 500, -3750)
        nt.nodes[-1].inputs[2].default_value = 1.0
        total = math_node(nt, 'MULTIPLY', total, damp, 600, -3900)
    dn = N(nt, 'ShaderNodeDisplacement', 1100, -500)
    dn.inputs['Midlevel'].default_value = 0.0
    dn.inputs['Scale'].default_value = 1.0
    nt.links.new(total, dn.inputs['Height'])
    nt.links.new(dn.outputs['Displacement'], out.inputs['Displacement'])

    # alpien: minder verzadigd; holtes donkerder; nat zand glanzend
    hs = N(nt, 'ShaderNodeHueSaturation', 500, 400)
    alp = N(nt, 'ShaderNodeAttribute', 100, 600); alp.attribute_name = 'm_alp'
    nt.links.new(math_node(nt, 'MULTIPLY_ADD', alp.outputs['Fac'], -0.45, 300, 600), hs.inputs['Saturation'])
    nt.nodes[-1].inputs[2].default_value = 1.0
    put(nt, hs.inputs['Color'], col)
    col = hs.outputs['Color']
    cav = N(nt, 'ShaderNodeAttribute', 500, 700); cav.attribute_name = 'm_cav'
    col = mix(nt, 'RGBA', math_node(nt, 'MULTIPLY', cav.outputs['Fac'], 0.55, 650, 700), col, (0.3, 0.3, 0.3, 1), 'MULTIPLY', 800, 500)
    wet = N(nt, 'ShaderNodeAttribute', 500, -600); wet.attribute_name = 'm_wet'
    col = mix(nt, 'RGBA', math_node(nt, 'MULTIPLY', wet.outputs['Fac'], 0.6, 650, -600), col, (0.5, 0.5, 0.5, 1), 'MULTIPLY', 800, 300)
    rough = mix(nt, 'FLOAT', wet.outputs['Fac'], rough, 0.15, x=800, y=-200)
    if shore is not None and water_lvl is not None:
        # natte strook vlak boven en onder de waterlijn: donkerder zand, glanzend
        wz = N(nt, 'ShaderNodeMapRange', 500, -850); wz.clamp = True
        wz.inputs['From Min'].default_value = water_lvl + 0.45; wz.inputs['From Max'].default_value = water_lvl + 0.05
        nt.links.new(sz.outputs['Z'], wz.inputs['Value'])
        col = mix(nt, 'RGBA', math_node(nt, 'MULTIPLY', wz.outputs['Result'], 0.8, 650, -850), col, (0.42, 0.4, 0.38, 1), 'MULTIPLY', 800, -850)
        rough = mix(nt, 'FLOAT', wz.outputs['Result'], rough, 0.1, x=800, y=-1000)
    # scheuren in de rots donker (vuil, schaduw, vocht)
    col = mix(nt, 'RGBA', math_node(nt, 'MULTIPLY', crack, 0.3, 650, 200), col, (0.45, 0.43, 0.41, 1), 'MULTIPLY', 800, 200)
    # korstmos/mos op naar boven gerichte rotsvlakken, in vlekken
    if rock_f is not None:
        geo = N(nt, 'ShaderNodeNewGeometry', 300, 1200)
        sep = N(nt, 'ShaderNodeSeparateXYZ', 450, 1200)
        nt.links.new(geo.outputs['Normal'], sep.inputs[0])
        up = N(nt, 'ShaderNodeMapRange', 600, 1200); up.clamp = True
        up.inputs['From Min'].default_value = 0.55; up.inputs['From Max'].default_value = 0.85
        nt.links.new(sep.outputs['Z'], up.inputs['Value'])
        ln = N(nt, 'ShaderNodeTexNoise', 450, 1400)
        ln.inputs['Scale'].default_value = 2.5; ln.inputs['Detail'].default_value = 8.0
        nt.links.new(tc.outputs['Object'], ln.inputs['Vector'])
        lm = N(nt, 'ShaderNodeMapRange', 600, 1400); lm.clamp = True
        lm.inputs['From Min'].default_value = 0.5; lm.inputs['From Max'].default_value = 0.62
        nt.links.new(ln.outputs['Fac'], lm.inputs['Value'])
        lf = math_node(nt, 'MULTIPLY', up.outputs['Result'], lm.outputs['Result'], 780, 1300)
        lf = math_node(nt, 'MULTIPLY', lf, rock_f, 900, 1300)
        sn = N(nt, 'ShaderNodeAttribute', 780, 1500); sn.attribute_name = 'm_snow'   # niet onder de sneeuw
        lf = math_node(nt, 'MULTIPLY', lf, math_node(nt, 'SUBTRACT', 1.0, sn.outputs['Fac'], 900, 1500), 1000, 1350)
        lf = math_node(nt, 'MULTIPLY', lf, 0.7, 1100, 1350)
        col = mix(nt, 'RGBA', lf, col, (0.36, 0.37, 0.2, 1), x=1100, y=1200)
        rough = mix(nt, 'FLOAT', lf, rough, 0.95, x=1100, y=1000)
    # grootschalige variatie tegen herhaling van texturen
    nz = N(nt, 'ShaderNodeTexNoise', 500, 900); nz.inputs['Scale'].default_value = 0.08
    nt.links.new(tc.outputs['Object'], nz.inputs['Vector'])
    mr = N(nt, 'ShaderNodeMapRange', 700, 900)
    mr.inputs['To Min'].default_value = 0.8; mr.inputs['To Max'].default_value = 1.2
    nt.links.new(nz.outputs['Fac'], mr.inputs['Value'])
    sc = N(nt, 'ShaderNodeVectorMath', 900, 700, operation='SCALE')
    put(nt, sc.inputs[0], col)
    nt.links.new(mr.outputs['Result'], sc.inputs['Scale'])
    nt.links.new(sc.outputs['Vector'], bsdf.inputs['Base Color'])
    put(nt, bsdf.inputs['Roughness'], rough)
    nm = N(nt, 'ShaderNodeNormalMap', 900, -400)
    put(nt, nm.inputs['Color'], nor)
    nt.links.new(nm.outputs['Normal'], bsdf.inputs['Normal'])
    spec = principled_input(bsdf, 'Specular IOR Level', 'Specular')
    if spec:
        spec.default_value = 0.35
    return mat


# ---------------------------------------------------------------- water, lucht, zon, nevel
def build_water(S):
    if not S['water']['enabled']:
        return
    lvl = S['water']['level']
    size = S['size'] * 80   # tot ver voorbij de horizon (anders zie je de rand van het water als grijs vlak)
    bpy.ops.mesh.primitive_cube_add(size=1)
    ob = bpy.context.active_object
    ob.name = 'Water'
    ob.scale = (size, size, lvl + 20)
    ob.location = (0, 0, (lvl - 20) / 2 + 0)
    ob.location.z = lvl - (lvl + 20) / 2
    mat = bpy.data.materials.new('TF_Water')
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = nt.nodes['Principled BSDF']
    bsdf.inputs['Base Color'].default_value = (0.03, 0.08, 0.09, 1)
    bsdf.inputs['Roughness'].default_value = 0.03
    bsdf.inputs['IOR'].default_value = 1.333
    # Test: spiegelend, donker water. Vanaf Normaal: doorzichtig water met lichtabsorptie (raytraced).
    clear_water = S.get('quality', {}).get('level', 'high') != 'test'
    if clear_water:
        tr = principled_input(bsdf, 'Transmission Weight', 'Transmission')
        if tr:
            tr.default_value = 1.0
    # Golven in wereldcoördinaten (de standaard 'Generated'-coördinaten van dit enorme blok gaven golven van
    # kilometers -> spiegelglad water). Drie lagen, hoogte in scene-eenheden (1 eenheid = 5 m):
    #   deining (~12 eenheden), windgolven (~1.5, gericht, verstoord) en fijne rimpels (~0.15, vervagen in de verte).
    pos = N(nt, 'ShaderNodeNewGeometry', -1400, -300).outputs['Position']
    wind = S.get('wind', 1.0)

    def wnoise(scale, detail, amp, x, y, vec=None):
        n = N(nt, 'ShaderNodeTexNoise', x, y)
        n.inputs['Scale'].default_value = scale
        n.inputs['Detail'].default_value = detail
        nt.links.new(vec or pos, n.inputs['Vector'])
        h = math_node(nt, 'MULTIPLY_ADD', n.outputs['Fac'], amp, x + 200, y)
        nt.nodes[-1].inputs[2].default_value = -0.5 * amp
        return h
    swell = wnoise(0.08, 2.0, 0.05 * wind, -1100, -100)
    # vlagen: grote rustige en ruwe plekken (anders is het wateroppervlak overal hetzelfde -> herhaling)
    gn = N(nt, 'ShaderNodeTexNoise', -1400, 100)
    gn.inputs['Scale'].default_value = 0.013
    gn.inputs['Detail'].default_value = 3.0
    nt.links.new(pos, gn.inputs['Vector'])
    gm = N(nt, 'ShaderNodeMapRange', -1250, 100); gm.clamp = True
    gm.inputs['From Min'].default_value = 0.35; gm.inputs['From Max'].default_value = 0.68
    gm.inputs['To Min'].default_value = 0.15; gm.inputs['To Max'].default_value = 1.3
    nt.links.new(gn.outputs['Fac'], gm.inputs['Value'])
    gust = gm.outputs['Result']
    # windgolven: banden dwars op de windrichting, verstoord met ruis zodat het geen ribbels worden
    rot = N(nt, 'ShaderNodeVectorRotate', -1250, -500); rot.rotation_type = 'Z_AXIS'
    rot.inputs['Angle'].default_value = math.radians(35)
    nt.links.new(pos, rot.inputs['Vector'])
    wv = N(nt, 'ShaderNodeTexWave', -1100, -500)
    wv.wave_type = 'BANDS'; wv.bands_direction = 'X'
    wv.inputs['Scale'].default_value = 0.09
    wv.inputs['Distortion'].default_value = 18.0
    wv.inputs['Detail'].default_value = 8.0
    if 'Detail Scale' in wv.inputs:
        wv.inputs['Detail Scale'].default_value = 3.0
    nt.links.new(rot.outputs['Vector'], wv.inputs['Vector'])
    wind_h = math_node(nt, 'MULTIPLY_ADD', wv.outputs['Fac'], 0.018 * wind, -900, -500)
    nt.nodes[-1].inputs[2].default_value = -0.009 * wind
    wind_h = math_node(nt, 'MULTIPLY', wind_h, gust, -750, -500)
    chop = math_node(nt, 'MULTIPLY', wnoise(0.9, 4.0, 0.012 * wind, -1100, -750), gust, -750, -750)
    ripple = wnoise(7.0, 3.0, 0.004 * wind, -1100, -1000)
    # rimpels vervagen met de afstand (anders flikkert het water in de verte)
    cd = N(nt, 'ShaderNodeCameraData', -1100, -1250)
    fade = N(nt, 'ShaderNodeMapRange', -900, -1250); fade.clamp = True
    fade.inputs['From Min'].default_value = 4.0; fade.inputs['From Max'].default_value = 60.0
    fade.inputs['To Min'].default_value = 1.0; fade.inputs['To Max'].default_value = 0.15
    nt.links.new(cd.outputs['View Distance'], fade.inputs['Value'])
    ripple = math_node(nt, 'MULTIPLY', ripple, fade.outputs['Result'], -700, -1000)
    h = math_node(nt, 'ADD', swell, wind_h, -700, -300)
    h = math_node(nt, 'ADD', h, chop, -600, -500)
    h = math_node(nt, 'ADD', h, ripple, -500, -700)
    bump = N(nt, 'ShaderNodeBump', -300, -300)
    bump.inputs['Strength'].default_value = 1.0
    bump.inputs['Distance'].default_value = 1.0
    nt.links.new(h, bump.inputs['Height'])
    nt.links.new(bump.outputs['Normal'], bsdf.inputs['Normal'])
    # iets ruwer waar de rimpels sterk zijn; in rustige plekken (vlagen) juist gladder -> grote, trage variatie
    rr = N(nt, 'ShaderNodeMapRange', -300, 0)
    rr.inputs['To Min'].default_value = 0.015; rr.inputs['To Max'].default_value = 0.045
    nt.links.new(fade.outputs['Result'], rr.inputs['Value'])
    rr.inputs['From Min'].default_value = 0.15; rr.inputs['From Max'].default_value = 1.0
    gr = math_node(nt, 'MULTIPLY_ADD', gust, 0.55, -150, 100)
    nt.nodes[-1].inputs[2].default_value = 0.45
    nt.links.new(math_node(nt, 'MULTIPLY', rr.outputs['Result'], gr, -100, 0), bsdf.inputs['Roughness'])
    if clear_water:
        vol = N(nt, 'ShaderNodeVolumeAbsorption', -300, -600)
        vol.inputs['Color'].default_value = (0.25, 0.55, 0.55, 1)
        vol.inputs['Density'].default_value = 0.6
        nt.links.new(vol.outputs[0], nt.nodes['Material Output'].inputs['Volume'])
    ob.data.materials.append(mat)


def build_world_and_sun(S):
    sun_dir = B(S['sun']['dir']).normalized()
    elev = S['sun']['elev']
    world = bpy.data.worlds.new('TF_World')
    bpy.context.scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    bg = nt.nodes['Background']
    sky = N(nt, 'ShaderNodeTexSky', -400, 0)
    for t in ('MULTIPLE_SCATTERING', 'NISHITA', 'SINGLE_SCATTERING', 'HOSEK_WILKIE'):
        try:
            sky.sky_type = t
            break
        except Exception:
            pass
    if hasattr(sky, 'sun_disc'):
        sky.sun_disc = False
    if hasattr(sky, 'sun_elevation'):
        sky.sun_elevation = math.radians(max(elev, 0.5))
    if hasattr(sky, 'sun_rotation'):
        sky.sun_rotation = math.atan2(sun_dir.x, sun_dir.y) % (2 * math.pi)
    if hasattr(sky, 'sun_direction'):
        sky.sun_direction = sun_dir
    if hasattr(sky, 'air_density'):
        sky.air_density = 1.0 + S['haze'] * 2
    for attr in ('aerosol_density', 'dust_density'):
        if hasattr(sky, attr):
            setattr(sky, attr, 1.0 + S['haze'] * 4)
    cl = S.get('clouds', {})
    cover = float(cl.get('cover', 0.0))
    ctype = float(cl.get('type', 0.0))       # 0 = stapelwolken, 1 = sluierwolken
    cseed = float(cl.get('seed', 1.0))
    sky_col = sky.outputs['Color']
    if cover > 0.01:
        sky_col = build_cloud_layer(nt, sky_col, cover, ctype, cseed, sun_dir)
    nt.links.new(sky_col, bg.inputs['Color'])
    bg.inputs['Strength'].default_value = S.get('skyStrength', 0.35)

    light = bpy.data.lights.new('Sun', 'SUN')
    low = 1 - min(1, max(0, (elev - 2) / 28))
    light.color = (1.0, 1 - 0.35 * low, 1 - 0.6 * low)
    # bij zware bewolking valt het directe zonlicht grotendeels weg (zacht, diffuus licht)
    overcast = min(1, max(0, (cover - 0.55) / 0.4))
    light.energy = S.get('sunStrength', 4.0) * min(1, max(0.05, elev / 8)) * (1 - 0.85 * overcast)
    if cover > 0.1 and ctype < 0.7:
        build_cloud_shadows(S, cover, cseed)
    light.angle = math.radians(0.8)
    ob = bpy.data.objects.new('Sun', light)
    ob.rotation_euler = (-sun_dir).to_track_quat('-Z', 'Y').to_euler()
    bpy.context.scene.collection.objects.link(ob)


def cloud_mask(nt, vec, cover, ctype, seed, x=-1200, y=-600):
    """Wolkendichtheid 0..1 uit 2D-coördinaten (vec). Stapelwolken: bol en scherp; sluierwolken: uitgerekt en zacht."""
    mp = N(nt, 'ShaderNodeMapping', x, y)
    mp.inputs['Scale'].default_value = (1.0, 1.0 - 0.75 * ctype, 1.0)   # sluierwolken in één richting uitgerekt
    mp.inputs['Location'].default_value = (seed * 3.17, seed * 1.31, seed * 0.77)
    nt.links.new(vec, mp.inputs['Vector'])
    nz = N(nt, 'ShaderNodeTexNoise', x + 200, y)
    nz.inputs['Scale'].default_value = 1.0
    nz.inputs['Detail'].default_value = 9.0
    nz.inputs['Roughness'].default_value = 0.52 + 0.18 * ctype
    if 'Distortion' in nz.inputs:
        nz.inputs['Distortion'].default_value = 0.3 + 0.9 * ctype
    nt.links.new(mp.outputs['Vector'], nz.inputs['Vector'])
    mr = N(nt, 'ShaderNodeMapRange', x + 400, y)
    mr.clamp = True
    lo = 0.64 - 0.36 * cover
    mr.inputs['From Min'].default_value = lo
    mr.inputs['From Max'].default_value = lo + 0.10 + 0.18 * ctype
    nt.links.new(nz.outputs['Fac'], mr.inputs['Value'])
    return mr.outputs['Result']


def build_cloud_layer(nt, sky_col, cover, ctype, seed, sun_dir):
    """Wolkenlaag in de wereld-shader: richting -> punt op een plat wolkendek, ruis -> wolken, belicht met de lucht."""
    tc = N(nt, 'ShaderNodeTexCoord', -2000, -600)
    sep = N(nt, 'ShaderNodeSeparateXYZ', -1800, -600)
    nt.links.new(tc.outputs['Generated'], sep.inputs[0])
    zc = math_node(nt, 'MAXIMUM', sep.outputs['Z'], 0.035, -1650, -750)
    scale = 1.6 - 0.6 * ctype
    u = math_node(nt, 'DIVIDE', sep.outputs['X'], zc, -1500, -550)
    v = math_node(nt, 'DIVIDE', sep.outputs['Y'], zc, -1500, -700)
    comb = N(nt, 'ShaderNodeCombineXYZ', -1350, -600)
    nt.links.new(math_node(nt, 'MULTIPLY', u, scale, -1420, -550), comb.inputs['X'])
    nt.links.new(math_node(nt, 'MULTIPLY', v, scale, -1420, -700), comb.inputs['Y'])
    dens = cloud_mask(nt, comb.outputs['Vector'], cover, ctype, seed, -1250, -600)
    # dichter bij de horizon vervagen (en geen wolken onder de horizon)
    hz = N(nt, 'ShaderNodeMapRange', -1000, -850); hz.clamp = True
    hz.inputs['From Min'].default_value = 0.0; hz.inputs['From Max'].default_value = 0.14
    nt.links.new(sep.outputs['Z'], hz.inputs['Value'])
    amount = math_node(nt, 'MULTIPLY', dens, hz.outputs['Result'], -800, -700)
    amount = math_node(nt, 'MULTIPLY', amount, 0.97 - 0.35 * ctype, -650, -700)
    # kleur: lucht ontkleurd en opgehelderd (zon-tint blijft bij zonsondergang), dikke kernen donkerder
    hs = N(nt, 'ShaderNodeHueSaturation', -800, -300)
    hs.inputs['Saturation'].default_value = 0.35
    hs.inputs['Value'].default_value = 2.4 - 1.0 * min(1, max(0, (cover - 0.55) / 0.4))
    nt.links.new(sky_col, hs.inputs['Color'])
    shade = math_node(nt, 'MULTIPLY_ADD', dens, -0.45 * (1 - ctype), -650, -450)
    nt.nodes[-1].inputs[2].default_value = 1.0
    lit = mix(nt, 'RGBA', shade, (0, 0, 0, 1), hs.outputs['Color'], 'MIX', -450, -350)
    return mix(nt, 'RGBA', amount, sky_col, lit, 'MIX', -250, -200)


def build_cloud_shadows(S, cover, seed):
    """Groot vlak hoog boven het land dat alleen schaduw werpt: wolkenschaduwen die over het landschap trekken."""
    size = S['size']
    bpy.ops.mesh.primitive_plane_add(size=1)
    ob = bpy.context.active_object
    ob.name = 'CloudShadows'
    ob.scale = (size * 30, size * 30, 1)
    ob.location = (0, 0, S['heightScale'] * 6 + 120)
    for attr in ('visible_camera', 'visible_diffuse', 'visible_glossy', 'visible_transmission', 'visible_volume_scatter'):
        if hasattr(ob, attr):
            setattr(ob, attr, False)
    ob.visible_shadow = True
    mat = bpy.data.materials.new('TF_CloudShadows')
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.remove(nt.nodes['Principled BSDF'])
    out = nt.nodes['Material Output']
    tc = N(nt, 'ShaderNodeTexCoord', -1600, 0)
    mp = N(nt, 'ShaderNodeMapping', -1450, 0)
    mp.inputs['Scale'].default_value = (1 / 90.0, 1 / 90.0, 1)
    nt.links.new(tc.outputs['Object'], mp.inputs['Vector'])
    m0 = N(nt, 'ShaderNodeMapping', -1300, 0)  # objectschaal wegwerken -> wereldmaat
    m0.inputs['Scale'].default_value = (size * 30, size * 30, 1)
    nt.links.new(tc.outputs['Object'], m0.inputs['Vector'])
    m1 = N(nt, 'ShaderNodeMapping', -1150, 0)
    m1.inputs['Scale'].default_value = (1 / 90.0, 1 / 90.0, 1)
    nt.links.new(m0.outputs['Vector'], m1.inputs['Vector'])
    dens = cloud_mask(nt, m1.outputs['Vector'], cover, 0.0, seed + 5.0, -1000, 0)
    tr = N(nt, 'ShaderNodeBsdfTransparent', -300, 200)
    holdout = N(nt, 'ShaderNodeBsdfDiffuse', -300, -100)
    holdout.inputs['Color'].default_value = (0, 0, 0, 1)
    ms = N(nt, 'ShaderNodeMixShader', 0, 0)
    nt.links.new(math_node(nt, 'MULTIPLY', dens, 0.8, -300, -300), ms.inputs[0])
    nt.links.new(tr.outputs[0], ms.inputs[1]); nt.links.new(holdout.outputs[0], ms.inputs[2])
    nt.links.new(ms.outputs[0], out.inputs['Surface'])
    ob.data.materials.append(mat)


def build_haze(S):
    haze = S['haze']
    if haze < 0.02:
        return
    size, H = S['size'], S['heightScale']
    bpy.ops.mesh.primitive_cube_add(size=1)
    ob = bpy.context.active_object
    ob.name = 'Haze'
    ob.scale = (size * 80, size * 80, H * 4)   # tot aan de horizon, zodat die zacht in de nevel verdwijnt
    ob.location = (0, 0, H * 2 - 2)
    mat = bpy.data.materials.new('TF_Haze')
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.remove(nt.nodes['Principled BSDF'])
    vol = N(nt, 'ShaderNodeVolumePrincipled', -200, 0)
    vol.inputs['Color'].default_value = (0.85, 0.9, 1.0, 1)
    # dichter bij de grond, ijler naar boven
    geo = N(nt, 'ShaderNodeNewGeometry', -900, 0)
    sep = N(nt, 'ShaderNodeSeparateXYZ', -700, 0)
    nt.links.new(geo.outputs['Position'], sep.inputs[0])
    e = math_node(nt, 'MULTIPLY', sep.outputs['Z'], -1.0 / max(1, H * 0.6), -500, 0)
    e = math_node(nt, 'EXPONENT', e, None, -350, 0)
    d = math_node(nt, 'MULTIPLY', e, 0.0002 + haze * 0.0022, -200, -200)
    nt.links.new(d, vol.inputs['Density'])
    if 'Anisotropy' in vol.inputs:
        vol.inputs['Anisotropy'].default_value = 0.4
    nt.links.new(vol.outputs[0], nt.nodes['Material Output'].inputs['Volume'])
    ob.data.materials.append(mat)
    ob.visible_shadow = False


# ---------------------------------------------------------------- assets
def asset_root():
    if 'TF_Assets' in bpy.data.collections:
        return bpy.data.collections['TF_Assets']
    c = bpy.data.collections.new('TF_Assets')
    bpy.context.scene.collection.children.link(c)
    bpy.context.view_layer.layer_collection.children['TF_Assets'].exclude = True
    return c


def make_asset(key, objs):
    c = bpy.data.collections.new('A_' + key)
    asset_root().children.link(c)
    for o in objs:
        for uc in list(o.users_collection):
            uc.objects.unlink(o)
        c.objects.link(o)
    return c


def leaf_translucency(mat):
    """Bladeren: licht schijnt erdoorheen (Translucent) en de alpha-uitsnede blijft behouden."""
    try:
        nt = mat.node_tree
        bsdf = next(n for n in nt.nodes if n.type == 'BSDF_PRINCIPLED')
        out = next(n for n in nt.nodes if n.type == 'OUTPUT_MATERIAL')
        base_link = bsdf.inputs['Base Color'].links[0].from_socket if bsdf.inputs['Base Color'].links else None
        alpha_link = bsdf.inputs['Alpha'].links[0].from_socket if bsdf.inputs['Alpha'].links else None
        tl = N(nt, 'ShaderNodeBsdfTranslucent', bsdf.location.x, bsdf.location.y - 500)
        if base_link:
            nt.links.new(base_link, tl.inputs['Color'])
        m1 = N(nt, 'ShaderNodeMixShader', out.location.x - 300, out.location.y)
        m1.inputs[0].default_value = 0.3
        nt.links.new(bsdf.outputs[0], m1.inputs[1])
        nt.links.new(tl.outputs[0], m1.inputs[2])
        final = m1.outputs[0]
        if alpha_link:
            tp = N(nt, 'ShaderNodeBsdfTransparent', out.location.x - 300, out.location.y + 200)
            m2 = N(nt, 'ShaderNodeMixShader', out.location.x - 150, out.location.y)
            nt.links.new(alpha_link, m2.inputs[0])
            nt.links.new(tp.outputs[0], m2.inputs[1])
            nt.links.new(m1.outputs[0], m2.inputs[2])
            final = m2.outputs[0]
        nt.links.new(final, out.inputs['Surface'])
        bsdf.inputs['Roughness'].default_value = 0.6
    except Exception as e:
        print('[TF] bladmateriaal niet aangepast', mat.name, e)


def import_tree_assets(S):
    rel = S.get('assets', {}).get('vegetation')
    if not rel:
        return {}
    path = os.path.join(ROOT, rel)
    if not os.path.exists(path):
        print('[TF] vegetatie-assets ontbreken:', path)
        return {}
    before = set(bpy.data.objects)
    bpy.ops.import_scene.gltf(filepath=path)
    new = [o for o in bpy.data.objects if o not in before]
    roots = [o for o in new if o.parent is None]
    assets = {}
    for r in roots:
        key = r.name.split('.')[0]
        objs = [r] + list(r.children_recursive)
        assets[key] = make_asset(key, objs)
        for o in objs:
            for slot in getattr(o, 'material_slots', []):
                if slot.material and 'leaf' in slot.material.name.lower():
                    leaf_translucency(slot.material)
    return assets


def import_ferns():
    try:
        path = ph_model('fern_02')
        alpha = download('https://dl.polyhaven.org/file/ph-assets/Models/jpg/1k/fern_02/fern_02_alpha_1k.jpg',
                         os.path.join(CACHE, 'models', 'fern_02', 'fern_02_alpha_1k.jpg'))
    except Exception as e:
        print('[TF] varens niet beschikbaar:', e)
        return {}
    before = set(bpy.data.objects)
    bpy.ops.import_scene.gltf(filepath=path)
    new = [o for o in bpy.data.objects if o not in before]
    meshes = sorted([o for o in new if o.type == 'MESH'], key=lambda o: o.name)
    assets = {}
    for i, o in enumerate(meshes):
        o.data = o.data.copy()
        o.data.transform(o.matrix_world)
        o.parent = None
        o.matrix_world.identity()
        vs = np.array([v.co[:] for v in o.data.vertices])
        mn, mx = vs.min(0), vs.max(0)
        h = max(1e-3, mx[2] - mn[2])
        cx, cy = (mn[0] + mx[0]) / 2, (mn[1] + mx[1]) / 2
        from mathutils import Matrix
        o.data.transform(Matrix.Scale(1 / h, 4) @ Matrix.Translation((-cx, -cy, -mn[2])))
        for slot in o.material_slots:
            m = slot.material
            if not m or getattr(m, '_tf_done', False):
                continue
            nt = m.node_tree
            bsdf = next(n for n in nt.nodes if n.type == 'BSDF_PRINCIPLED')
            if not bsdf.inputs['Alpha'].links:
                im = N(nt, 'ShaderNodeTexImage', bsdf.location.x - 400, bsdf.location.y - 600)
                im.image = bpy.data.images.load(alpha, check_existing=True)
                im.image.colorspace_settings.name = 'Non-Color'
                nt.links.new(im.outputs['Color'], bsdf.inputs['Alpha'])
            leaf_translucency(m)
        assets[f'fern_{i}'] = make_asset(f'fern_{i}', [o])
    for o in new:
        if o.type != 'MESH' and o.name in bpy.data.objects:
            bpy.data.objects.remove(o)
    return assets


def simple_mat(name, color, rough=0.6):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    b = m.node_tree.nodes['Principled BSDF']
    b.inputs['Base Color'].default_value = color
    b.inputs['Roughness'].default_value = rough
    return m


def build_flowers():
    """6 bloemsoorten (zelfde volgorde als in de browser), hoogte 1, steel op de oorsprong."""
    colors = [(0.95, 0.95, 0.92), (0.95, 0.8, 0.15), (0.55, 0.35, 0.85), (0.85, 0.2, 0.18), (0.95, 0.6, 0.75), (0.3, 0.45, 0.95)]
    stem_m = simple_mat('TF_FlowerStem', (0.12, 0.3, 0.06, 1))
    heart_m = simple_mat('TF_FlowerHeart', (0.9, 0.7, 0.15, 1))
    assets = {}
    for ci, c in enumerate(colors):
        petal_m = simple_mat(f'TF_Petal_{ci}', (*c, 1), 0.45)
        petal_m.node_tree.nodes['Principled BSDF'].inputs['Subsurface Weight' if 'Subsurface Weight' in petal_m.node_tree.nodes['Principled BSDF'].inputs else 'Subsurface'].default_value = 0.2
        bm = bmesh.new()
        r = bmesh.ops.create_cone(bm, cap_ends=False, segments=5, radius1=0.012, radius2=0.008, depth=1.0)
        bmesh.ops.translate(bm, verts=r['verts'], vec=(0, 0, 0.5))
        for f in bm.faces:
            f.material_index = 0
        for i in range(6):
            a = i / 6 * math.tau
            res = bmesh.ops.create_circle(bm, cap_ends=True, segments=6, radius=0.06)
            vs = res['verts']
            bmesh.ops.scale(bm, verts=vs, vec=(0.55, 1, 1))
            bmesh.ops.translate(bm, verts=vs, vec=(0, 0.065, 0))
            bmesh.ops.rotate(bm, verts=vs, cent=(0, 0, 0), matrix=__import__('mathutils').Matrix.Rotation(0.35, 3, 'X'))
            bmesh.ops.rotate(bm, verts=vs, cent=(0, 0, 0), matrix=__import__('mathutils').Matrix.Rotation(a, 3, 'Z'))
            bmesh.ops.translate(bm, verts=vs, vec=(0, 0, 1.0))
            for f in {f for v in vs for f in v.link_faces}:
                f.material_index = 1
        res = bmesh.ops.create_uvsphere(bm, u_segments=8, v_segments=5, radius=0.03)
        bmesh.ops.translate(bm, verts=res['verts'], vec=(0, 0, 1.01))
        for f in {f for v in res['verts'] for f in v.link_faces}:
            f.material_index = 2
        me = bpy.data.meshes.new(f'Flower_{ci}')
        bm.to_mesh(me); bm.free()
        for m in (stem_m, petal_m, heart_m):
            me.materials.append(m)
        ob = bpy.data.objects.new(f'Flower_{ci}', me)
        bpy.context.scene.collection.objects.link(ob)
        assets[f'flower_{ci}'] = make_asset(f'flower_{ci}', [ob])
    return assets


def build_boulder():
    bm = bmesh.new()
    bmesh.ops.create_icosphere(bm, subdivisions=4, radius=1.0)
    for v in bm.verts:
        p = v.co
        d = 1 + 0.28 * mnoise.noise(p * 1.4) + 0.12 * mnoise.noise(p * 4 + Vector((3, 1, 7)))
        v.co = p * d
        if v.co.z < -0.2:
            v.co.z = -0.2 + (v.co.z + 0.2) * 0.3
    me = bpy.data.meshes.new('Boulder')
    bm.to_mesh(me); bm.free()
    me.shade_smooth() if hasattr(me, 'shade_smooth') else None
    mat = bpy.data.materials.new('TF_Boulder')
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = nt.nodes['Principled BSDF']
    t = ph_tex('rock_boulder_dry', '1k')
    tc = N(nt, 'ShaderNodeTexCoord', -1200, 0)
    mp = N(nt, 'ShaderNodeMapping', -1000, 0)
    mp.inputs['Scale'].default_value = (0.7, 0.7, 0.7)
    nt.links.new(tc.outputs['Object'], mp.inputs['Vector'])
    for key, sock, nc, y in (('diff', 'Base Color', False, 200), ('rough', 'Roughness', True, -100)):
        if key in t:
            im = N(nt, 'ShaderNodeTexImage', -700, y)
            im.image = bpy.data.images.load(t[key], check_existing=True)
            if nc:
                im.image.colorspace_settings.name = 'Non-Color'
            im.projection = 'BOX'; im.projection_blend = 0.3
            nt.links.new(mp.outputs['Vector'], im.inputs['Vector'])
            if key == 'diff':   # iets donkerder en met mos aan de bovenkant
                darker = mix(nt, 'RGBA', 1.0, im.outputs['Color'], (0.6, 0.6, 0.58, 1), 'MULTIPLY', -400, 200)
                gz = N(nt, 'ShaderNodeNewGeometry', -700, 500)
                sep = N(nt, 'ShaderNodeSeparateXYZ', -550, 500)
                nt.links.new(gz.outputs['Normal'], sep.inputs[0])
                moss = N(nt, 'ShaderNodeMapRange', -400, 500)
                moss.inputs['From Min'].default_value = 0.6; moss.inputs['From Max'].default_value = 0.95
                moss.inputs['To Max'].default_value = 0.55
                nt.links.new(sep.outputs['Z'], moss.inputs['Value'])
                nt.links.new(mix(nt, 'RGBA', moss.outputs['Result'], darker, (0.12, 0.16, 0.05, 1), x=-200, y=300), bsdf.inputs[sock])
            else:
                nt.links.new(im.outputs['Color'], bsdf.inputs[sock])
    if 'nor' in t:
        im = N(nt, 'ShaderNodeTexImage', -700, -400)
        im.image = bpy.data.images.load(t['nor'], check_existing=True)
        im.image.colorspace_settings.name = 'Non-Color'
        im.projection = 'BOX'; im.projection_blend = 0.3
        nt.links.new(mp.outputs['Vector'], im.inputs['Vector'])
        nm = N(nt, 'ShaderNodeNormalMap', -300, -400)
        nt.links.new(im.outputs['Color'], nm.inputs['Color'])
        nt.links.new(nm.outputs['Normal'], bsdf.inputs['Normal'])
    if 'diff' not in t:
        bsdf.inputs['Base Color'].default_value = (0.45, 0.42, 0.38, 1)
    me.materials.append(mat)
    ob = bpy.data.objects.new('Boulder', me)
    bpy.context.scene.collection.objects.link(ob)
    return {'boulder': make_asset('boulder', [ob])}


# Grassoorten: (naam, sprieten, hoogte min/max, breedte, kleur onder/boven-donker, kleur onder/boven-licht, zaadpluimen)
GRASS_KINDS = (
    ('lush', 26, 0.45, 0.85, 0.035, (0.08, 0.20, 0.03), (0.30, 0.42, 0.10), False),
    ('tall', 18, 0.80, 1.35, 0.028, (0.10, 0.22, 0.04), (0.38, 0.44, 0.14), True),
    ('dry',  20, 0.40, 0.95, 0.030, (0.22, 0.24, 0.08), (0.55, 0.50, 0.26), True),
)


def grass_material(name, dark, light):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = nt.nodes['Principled BSDF']
    out = nt.nodes['Material Output']
    oi = N(nt, 'ShaderNodeObjectInfo', -900, 200)
    ramp = N(nt, 'ShaderNodeValToRGB', -700, 200)
    ramp.color_ramp.elements[0].color = (*dark, 1)
    ramp.color_ramp.elements[1].color = (*light, 1)
    nt.links.new(oi.outputs['Random'], ramp.inputs['Fac'])
    hA = N(nt, 'ShaderNodeAttribute', -700, -100); hA.attribute_name = 'h'
    shade = mix(nt, 'RGBA', math_node(nt, 'MULTIPLY_ADD', hA.outputs['Fac'], 0.75, -500, -100), (0.03, 0.06, 0.015, 1), ramp.outputs['Color'], x=-300, y=100)
    nt.nodes[-2].inputs[2].default_value = 0.25
    nt.links.new(shade, bsdf.inputs['Base Color'])
    bsdf.inputs['Roughness'].default_value = 0.5
    spec = principled_input(bsdf, 'Specular IOR Level', 'Specular')
    if spec:
        spec.default_value = 0.4
    tl = N(nt, 'ShaderNodeBsdfTranslucent', 0, -300)
    nt.links.new(shade, tl.inputs['Color'])
    ms = N(nt, 'ShaderNodeMixShader', 300, 0)
    ms.inputs[0].default_value = 0.4
    nt.links.new(bsdf.outputs[0], ms.inputs[1]); nt.links.new(tl.outputs[0], ms.inputs[2])
    nt.links.new(ms.outputs[0], out.inputs['Surface'])
    return mat


def build_grass_clump(tree_size):
    """Drie soorten grasplukjes (hoogte ~1) in één collectie; attribuut 'h' = hoogte langs de spriet."""
    seed_m = simple_mat('TF_GrassSeed', (0.42, 0.36, 0.2, 1), 0.7)
    objs = []
    for ki, (kname, blades, hmin, hmax, width, dark, light, seeds) in enumerate(GRASS_KINDS):
        rnd = random.Random(77 + ki * 13)
        verts, faces, hs, mats = [], [], [], []
        for _ in range(blades):
            r = math.sqrt(rnd.random()) * 0.9
            a = rnd.random() * math.tau
            bx, by = math.cos(a) * r, math.sin(a) * r
            yaw = rnd.random() * math.tau
            cx, sy = math.cos(yaw), math.sin(yaw)
            w = width * (0.8 + rnd.random() * 0.6)
            hh = hmin + rnd.random() * (hmax - hmin)
            lean = 0.15 + rnd.random() * 0.4
            la = rnd.random() * math.tau
            lx, ly = math.cos(la) * lean, math.sin(la) * lean
            base = len(verts)
            # 5 segmenten: vloeiend gebogen sprieten
            levels = ((0, 1), (0.25, 0.95), (0.5, 0.8), (0.72, 0.6), (0.88, 0.38))
            for t, wf in levels:
                z, off = t * hh, t * t
                px, py = bx + lx * off, by + ly * off
                verts += [(px - cx * w * wf, py - sy * w * wf, z), (px + cx * w * wf, py + sy * w * wf, z)]
                hs += [t, t]
            verts.append((bx + lx, by + ly, hh)); hs.append(1.0)
            for s in range(len(levels) - 1):
                i = base + s * 2
                faces.append((i, i + 1, i + 3, i + 2)); mats.append(0)
            last = base + (len(levels) - 1) * 2
            faces.append((last, last + 1, last + 2)); mats.append(0)
            if seeds and rnd.random() < 0.35:   # zaadpluim: smal ruitje aan de top
                tx, ty, tz = bx + lx, by + ly, hh
                s0 = len(verts)
                verts += [(tx, ty, tz), (tx + cx * 0.02, ty + sy * 0.02, tz + 0.06),
                          (tx + lx * 0.15, ty + ly * 0.15, tz + 0.16), (tx - cx * 0.02, ty - sy * 0.02, tz + 0.06)]
                hs += [1.0, 1.0, 1.0, 1.0]
                faces.append((s0, s0 + 1, s0 + 2, s0 + 3)); mats.append(1)
        me = bpy.data.meshes.new(f'Grass_{kname}')
        me.from_pydata(verts, [], faces)
        me.polygons.foreach_set('material_index', mats)
        me.polygons.foreach_set('use_smooth', [True] * len(faces))
        at = me.attributes.new('h', 'FLOAT', 'POINT')
        at.data.foreach_set('value', hs)
        me.materials.append(grass_material(f'TF_Grass_{kname}', dark, light))
        me.materials.append(seed_m)
        ob = bpy.data.objects.new(f'Grass_{ki}_{kname}', me)
        bpy.context.scene.collection.objects.link(ob)
        objs.append(ob)
    return make_asset('grass', objs)


# ---------------------------------------------------------------- Geometry Nodes
def gn_new(name):
    ng = bpy.data.node_groups.new(name, 'GeometryNodeTree')
    ng.interface.new_socket(name='Geometry', in_out='INPUT', socket_type='NodeSocketGeometry')
    ng.interface.new_socket(name='Geometry', in_out='OUTPUT', socket_type='NodeSocketGeometry')
    return ng


def named(ng, name, dtype, x=0, y=0):
    n = N(ng, 'GeometryNodeInputNamedAttribute', x, y)
    n.data_type = dtype
    n.inputs['Name'].default_value = name
    return n.outputs['Attribute']


def to_rotation(ng, vec_socket, target):
    try:
        e2r = N(ng, 'FunctionNodeEulerToRotation', -200, -300)
        ng.links.new(vec_socket, e2r.inputs[0])
        ng.links.new(e2r.outputs[0], target)
    except Exception:
        ng.links.new(vec_socket, target)


def instance_group(key, coll):
    """Eigen node-groep per soort, met de collectie er direct in (werkt in Blender 4.x en 5.x)."""
    ng = gn_new('TF_Instance_' + key)
    gi = N(ng, 'NodeGroupInput', -800, 0)
    go = N(ng, 'NodeGroupOutput', 400, 0)
    ci = N(ng, 'GeometryNodeCollectionInfo', -500, -150)
    ci.transform_space = 'ORIGINAL'
    ci.inputs['Reset Children'].default_value = True
    ci.inputs['Collection'].default_value = coll
    iop = N(ng, 'GeometryNodeInstanceOnPoints', 100, 0)
    ng.links.new(gi.outputs['Geometry'], iop.inputs['Points'])
    ng.links.new(ci.outputs['Instances'], iop.inputs['Instance'])
    to_rotation(ng, named(ng, 'rot', 'FLOAT_VECTOR', -500, -350), iop.inputs['Rotation'])
    ng.links.new(named(ng, 'scl', 'FLOAT_VECTOR', -500, -500), iop.inputs['Scale'])
    ng.links.new(iop.outputs['Instances'], go.inputs['Geometry'])
    return ng


def view_frustum(cam, S):
    """Camera-gegevens voor het wegfilteren van alles buiten beeld (met marge voor schaduwen)."""
    bpy.context.view_layer.update()
    r = S['render']
    ty = math.tan(cam.data.angle_y / 2)
    tx = ty * r['width'] / r['height']
    return {'inv': np.array(cam.matrix_world.inverted(), dtype=np.float64),
            'tx': tx * 1.15, 'ty': ty * 1.15,
            'loc': np.array(cam.matrix_world.translation),
            'fwd': np.array(cam.matrix_world.to_3x3() @ Vector((0, 0, -1))),
            'half': math.atan(math.hypot(tx, ty))}


def in_frustum(a, F):
    """Bol-om-frustum test per instantie; hoogte van boom/plant telt mee via de schaal."""
    h = a[:, 9].astype(np.float64)
    p = a[:, 0:3].astype(np.float64).copy()
    p[:, 2] += h * 0.5
    c = p @ F['inv'][:3, :3].T + F['inv'][:3, 3]
    depth = -c[:, 2]
    rad = h * 0.6 + 0.5
    kx = math.sqrt(1 + F['tx'] ** 2)
    ky = math.sqrt(1 + F['ty'] ** 2)
    ok = depth > -rad
    ok &= np.abs(c[:, 0]) - F['tx'] * depth <= rad * kx
    ok &= np.abs(c[:, 1]) - F['ty'] * depth <= rad * ky
    ok |= np.linalg.norm(p - F['loc'], axis=1) < 6.0  # vlak bij de camera: altijd houden (schaduw)
    return ok


def scatter_points(key, arr, coll, F=None):
    a = arr.reshape(-1, 10)
    if F is not None and len(a):
        before = len(a)
        a = a[in_frustum(a, F)]
        print(f'[TF] {key}: {len(a)}/{before} in beeld', flush=True)
    n = len(a)
    if n == 0:
        return
    me = bpy.data.meshes.new('pts_' + key)
    me.vertices.add(n)
    me.vertices.foreach_set('co', a[:, 0:3].ravel())
    eul = np.array([Quaternion((r[3], r[4], r[5], r[6])).to_euler('XYZ')[:] for r in a], dtype=np.float32)
    me.attributes.new('rot', 'FLOAT_VECTOR', 'POINT').data.foreach_set('vector', eul.ravel())
    me.attributes.new('scl', 'FLOAT_VECTOR', 'POINT').data.foreach_set('vector', a[:, 7:10].ravel())
    ob = bpy.data.objects.new('Scatter_' + key, me)
    bpy.context.scene.collection.objects.link(ob)
    mod = ob.modifiers.new('TF_Instances', 'NODES')
    mod.node_group = instance_group(key, coll)


def grass_scatter(terrain, clump, cam, S):
    g = S.get('grass', {})
    density = g.get('density', 250.0)
    radius = g.get('radius', 35.0)
    scale = g.get('scale', 0.12)
    ng = gn_new('TF_Grass')
    go = N(ng, 'NodeGroupOutput', 1200, 0)
    ti = N(ng, 'GeometryNodeObjectInfo', -900, 200); ti.transform_space = 'RELATIVE'
    ti.inputs['Object'].default_value = terrain
    ci = N(ng, 'GeometryNodeObjectInfo', -900, -200); ci.transform_space = 'RELATIVE'
    ci.inputs['Object'].default_value = cam
    pos = N(ng, 'GeometryNodeInputPosition', -900, -400)
    dist = N(ng, 'ShaderNodeVectorMath', -650, -300, operation='DISTANCE')
    ng.links.new(pos.outputs[0], dist.inputs[0]); ng.links.new(ci.outputs['Location'], dist.inputs[1])
    near = N(ng, 'ShaderNodeMath', -500, -150, operation='LESS_THAN')
    ng.links.new(dist.outputs['Value'], near.inputs[0]); near.inputs[1].default_value = radius
    # alleen gras binnen de kijkkegel van de camera (+10° marge), of vlak bij de camera
    F = view_frustum(cam, S)
    sub = N(ng, 'ShaderNodeVectorMath', -650, -600, operation='SUBTRACT')
    ng.links.new(pos.outputs[0], sub.inputs[0]); ng.links.new(ci.outputs['Location'], sub.inputs[1])
    nrm = N(ng, 'ShaderNodeVectorMath', -500, -600, operation='NORMALIZE')
    ng.links.new(sub.outputs[0], nrm.inputs[0])
    dot = N(ng, 'ShaderNodeVectorMath', -350, -600, operation='DOT_PRODUCT')
    ng.links.new(nrm.outputs[0], dot.inputs[0]); dot.inputs[1].default_value = tuple(F['fwd'])
    cone = N(ng, 'ShaderNodeMath', -200, -600, operation='GREATER_THAN')
    ng.links.new(dot.outputs['Value'], cone.inputs[0])
    cone.inputs[1].default_value = math.cos(min(F['half'] + math.radians(10), math.radians(89)))
    close = N(ng, 'ShaderNodeMath', -200, -750, operation='LESS_THAN')
    ng.links.new(dist.outputs['Value'], close.inputs[0]); close.inputs[1].default_value = 2.0
    vis = N(ng, 'ShaderNodeMath', -50, -650, operation='MAXIMUM')
    ng.links.new(cone.outputs[0], vis.inputs[0]); ng.links.new(close.outputs[0], vis.inputs[1])
    sel = N(ng, 'ShaderNodeMath', -400, -200, operation='MULTIPLY')
    ng.links.new(near.outputs[0], sel.inputs[0]); ng.links.new(vis.outputs[0], sel.inputs[1])
    fall = N(ng, 'ShaderNodeMapRange', -400, -450); fall.clamp = True
    ng.links.new(dist.outputs['Value'], fall.inputs['Value'])
    fall.inputs['From Min'].default_value = radius * 0.3; fall.inputs['From Max'].default_value = radius
    fall.inputs['To Min'].default_value = 1.0; fall.inputs['To Max'].default_value = 0.15
    d1 = N(ng, 'ShaderNodeMath', -200, -100, operation='MULTIPLY')
    ng.links.new(named(ng, 'grass_d', 'FLOAT', -400, 0), d1.inputs[0]); d1.inputs[1].default_value = density
    d2 = N(ng, 'ShaderNodeMath', 0, -100, operation='MULTIPLY')
    ng.links.new(d1.outputs[0], d2.inputs[0]); ng.links.new(fall.outputs['Result'], d2.inputs[1])
    dp = N(ng, 'GeometryNodeDistributePointsOnFaces', 250, 100)
    dp.distribute_method = 'RANDOM'
    ng.links.new(ti.outputs['Geometry'], dp.inputs['Mesh'])
    ng.links.new(sel.outputs[0], dp.inputs['Selection'])
    ng.links.new(d2.outputs[0], dp.inputs['Density'])
    co = N(ng, 'GeometryNodeCollectionInfo', 250, 400); co.transform_space = 'ORIGINAL'
    co.inputs['Collection'].default_value = clump
    co.inputs['Separate Children'].default_value = True
    co.inputs['Reset Children'].default_value = True
    # soort kiezen: vooral fris gras, wat hoog gras, en meer droog gras hoger op de berg
    rk = N(ng, 'FunctionNodeRandomValue', 250, -650); rk.data_type = 'FLOAT'
    live(rk.inputs)[-1].default_value = 31
    alp_t = N(ng, 'ShaderNodeMath', 250, -850, operation='MULTIPLY_ADD')
    ng.links.new(named(ng, 'm_alp', 'FLOAT', 50, -850), alp_t.inputs[0])
    alp_t.inputs[1].default_value = -0.55; alp_t.inputs[2].default_value = 0.9
    k1 = N(ng, 'ShaderNodeMath', 450, -650, operation='GREATER_THAN')
    ng.links.new(live(rk.outputs)[0], k1.inputs[0]); k1.inputs[1].default_value = 0.6
    k2 = N(ng, 'ShaderNodeMath', 450, -800, operation='GREATER_THAN')
    ng.links.new(live(rk.outputs)[0], k2.inputs[0]); ng.links.new(alp_t.outputs[0], k2.inputs[1])
    kind = N(ng, 'ShaderNodeMath', 600, -700, operation='ADD')
    ng.links.new(k1.outputs[0], kind.inputs[0]); ng.links.new(k2.outputs[0], kind.inputs[1])
    rz = N(ng, 'FunctionNodeRandomValue', 250, -250); rz.data_type = 'FLOAT'
    live(rz.inputs)[1].default_value = math.tau
    comb = N(ng, 'ShaderNodeCombineXYZ', 450, -250)
    ng.links.new(live(rz.outputs)[0], comb.inputs['Z'])
    rs = N(ng, 'FunctionNodeRandomValue', 250, -450); rs.data_type = 'FLOAT'
    live(rs.inputs)[0].default_value = scale * 0.6; live(rs.inputs)[1].default_value = scale * 1.4
    live(rs.inputs)[-1].default_value = 7  # seed
    iop = N(ng, 'GeometryNodeInstanceOnPoints', 800, 100)
    ng.links.new(dp.outputs['Points'], iop.inputs['Points'])
    ng.links.new(co.outputs['Instances'], iop.inputs['Instance'])
    iop.inputs['Pick Instance'].default_value = True
    ng.links.new(kind.outputs[0], iop.inputs['Instance Index'])
    to_rotation(ng, comb.outputs[0], iop.inputs['Rotation'])
    ng.links.new(live(rs.outputs)[0], iop.inputs['Scale'])
    ng.links.new(iop.outputs['Instances'], go.inputs['Geometry'])
    me = bpy.data.meshes.new('GrassScatter')
    ob = bpy.data.objects.new('GrassScatter', me)
    bpy.context.scene.collection.objects.link(ob)
    ob.modifiers.new('TF_Grass', 'NODES').node_group = ng


# ---------------------------------------------------------------- biomen (Geo-Scatter-achtig verspreidsysteem)
# Echte maten van de Poly Haven-modellen (meters) -> scene-eenheden. Bomen zijn ~3 eenheden (~15 m).
UNIT = 0.2

# Soorten: Poly Haven-modellen (CC0). align = met de helling mee (stenen, mos, takken); plant = bladeren doorschijnend.
SPECIES = {
    'dandelion':  {'assets': ['dandelion_01'], 'size': (0.7, 1.4), 'align': False, 'plant': True},
    'weeds':      {'assets': ['weed_plant_02'], 'size': (0.6, 1.2), 'align': False, 'plant': True},
    'sorrel':     {'assets': ['shrub_sorrel_01'], 'size': (0.8, 1.6), 'align': False, 'plant': True},
    'periwinkle': {'assets': ['periwinkle_plant'], 'size': (0.7, 1.3), 'align': False, 'plant': True},
    'nettle':     {'assets': ['nettle_plant'], 'size': (0.7, 1.3), 'align': False, 'plant': True},
    'shrubs':     {'assets': ['shrub_02', 'shrub_03', 'shrub_04'], 'size': (0.6, 1.3), 'align': False, 'plant': True},
    'saplings':   {'assets': ['pine_sapling_small'], 'size': (0.5, 1.2), 'align': False, 'plant': True},
    'moss':       {'assets': ['moss_01'], 'size': (0.8, 1.6), 'align': True, 'plant': False},
    'branches':   {'assets': ['dry_branches_medium_01'], 'size': (0.7, 1.3), 'align': True, 'plant': False},
    'stumps':     {'assets': ['tree_stump_01', 'tree_stump_02'], 'size': (0.8, 1.3), 'align': False, 'plant': False},
    'deadwood':   {'assets': ['dead_tree_trunk'], 'size': (0.7, 1.1), 'align': True, 'plant': False},
    'mossrocks':  {'assets': ['rock_moss_set_01', 'rock_moss_set_02'], 'size': (0.7, 1.8), 'align': True, 'plant': False},
    'stones':     {'assets': ['stone_01', 'rock_07', 'rock_09'], 'size': (0.4, 1.6), 'align': True, 'plant': False},
    # kiezels/grind: dezelfde stenen, veel kleiner en veel dichter (zelfde meshes -> nauwelijks extra geheugen)
    'pebbles':    {'assets': ['stone_01', 'rock_07', 'rock_09'], 'size': (0.06, 0.28), 'align': True, 'plant': False},
    'gazania':    {'assets': ['flower_gazania'], 'size': (0.8, 1.5), 'align': False, 'plant': True},
    'ursinia':    {'assets': ['flower_ursinia'], 'size': (0.8, 1.5), 'align': False, 'plant': True},
    'empodium':   {'assets': ['flower_empodium'], 'size': (0.8, 1.5), 'align': False, 'plant': True},
    'rooibos':    {'assets': ['wild_rooibos_bush'], 'size': (0.6, 1.2), 'align': False, 'plant': True},
}

# Maskers (uit de terrein-attributen): lijst van (attribuut, van, tot, omgekeerd)
MASKS = {
    'meadow': [('grass_d', 0.25, 0.75, False), ('m_forest', 0.05, 0.35, True)],
    'forest': [('m_forest', 0.15, 0.5, False)],
    'edge':   [('m_forest', 0.03, 0.18, False), ('m_forest', 0.35, 0.6, True)],
    'rocky':  [('m_rock', 0.15, 0.55, False)],
    'scree':  [('m_sed', 0.15, 0.6, False)],
    'open':   [('m_forest', 0.1, 0.4, True), ('m_rock', 0.3, 0.6, True)],
    'alpine': [('m_alp', 0.1, 0.7, False), ('m_rock', 0.4, 0.7, True)],
    'beach':  [('m_sand', 0.2, 0.6, False)],
    'ledge':  [('m_rock', 0.1, 0.35, False), ('m_rock', 0.5, 0.8, True)],   # rand van rotspartijen
    'path':   [('grass_d', 0.05, 0.3, False), ('grass_d', 0.5, 0.8, True)], # waar het gras dunner wordt
}
GLOBAL_MASK = [('m_snow', 0.1, 0.4, True), ('m_wet', 0.3, 0.8, True)]

# Biomen: (soort, dichtheid per eenheid² bij masker 1, masker, (vlekschaal, vlekdrempel) of None, bereik x grasstraal)
BIOMES = {
    'gemengd': [
        ('dandelion', 8.0, 'meadow', (0.9, 0.45), 1.0), ('weeds', 2.0, 'meadow', (0.6, 0.5), 1.0),
        ('sorrel', 3.0, 'meadow', (1.3, 0.5), 1.0), ('periwinkle', 4.0, 'edge', (1.1, 0.4), 1.0),
        ('nettle', 2.0, 'edge', (0.8, 0.5), 1.0), ('moss', 3.0, 'forest', (0.7, 0.35), 1.0),
        ('branches', 0.8, 'forest', None, 1.5), ('shrubs', 0.12, 'edge', (0.4, 0.3), 3.0),
        ('shrubs', 0.03, 'meadow', (0.3, 0.55), 3.0), ('saplings', 0.04, 'edge', (0.5, 0.4), 3.0),
        ('stumps', 0.04, 'forest', None, 3.0), ('deadwood', 0.015, 'forest', None, 3.0),
        ('mossrocks', 0.1, 'forest', (0.5, 0.45), 3.0), ('stones', 0.35, 'scree', None, 3.0),
        ('stones', 0.12, 'rocky', None, 3.0),
        ('pebbles', 18.0, 'scree', (1.4, 0.35), 0.25), ('pebbles', 10.0, 'beach', (1.0, 0.4), 0.25),
        ('pebbles', 6.0, 'ledge', (1.2, 0.4), 0.25), ('pebbles', 3.0, 'path', (1.6, 0.5), 0.25),
        ('branches', 0.3, 'beach', None, 1.5), ('weeds', 1.5, 'ledge', (0.9, 0.45), 1.0),
        ('moss', 2.0, 'ledge', (0.8, 0.4), 1.0),
    ],
    'naaldbos': [
        ('moss', 6.0, 'forest', (0.7, 0.3), 1.0), ('branches', 1.5, 'forest', None, 1.5),
        ('periwinkle', 2.0, 'edge', (1.0, 0.45), 1.0), ('weeds', 1.0, 'meadow', (0.6, 0.5), 1.0),
        ('saplings', 0.12, 'edge', (0.5, 0.3), 3.0), ('saplings', 0.03, 'forest', (0.5, 0.5), 3.0),
        ('stumps', 0.08, 'forest', None, 3.0), ('deadwood', 0.04, 'forest', None, 3.0),
        ('mossrocks', 0.2, 'forest', (0.5, 0.4), 3.0), ('shrubs', 0.06, 'edge', (0.4, 0.35), 3.0),
        ('stones', 0.3, 'scree', None, 3.0),
        ('pebbles', 12.0, 'scree', (1.4, 0.35), 0.25), ('pebbles', 6.0, 'beach', (1.0, 0.4), 0.25),
        ('moss', 2.5, 'ledge', (0.8, 0.35), 1.0), ('branches', 0.4, 'beach', None, 1.5),
    ],
    'alpien': [
        ('stones', 0.8, 'scree', None, 3.0), ('stones', 0.4, 'rocky', None, 3.0),
        ('stones', 0.15, 'alpine', (0.6, 0.4), 3.0), ('moss', 2.5, 'alpine', (0.9, 0.4), 1.0),
        ('dandelion', 3.0, 'meadow', (0.9, 0.55), 1.0), ('sorrel', 2.0, 'alpine', (1.2, 0.45), 1.0),
        ('shrubs', 0.04, 'open', (0.4, 0.55), 3.0), ('mossrocks', 0.12, 'open', (0.4, 0.5), 3.0),
        ('pebbles', 25.0, 'scree', (1.4, 0.3), 0.25), ('pebbles', 12.0, 'alpine', (1.1, 0.4), 0.25),
        ('pebbles', 8.0, 'ledge', (1.2, 0.35), 0.25), ('pebbles', 8.0, 'beach', (1.0, 0.4), 0.25),
        ('weeds', 1.0, 'ledge', (0.9, 0.5), 1.0),
    ],
    'bloemenveld': [
        ('gazania', 6.0, 'meadow', (0.8, 0.4), 1.0), ('ursinia', 6.0, 'meadow', (0.8, 0.4), 1.0),
        ('empodium', 4.0, 'meadow', (1.2, 0.45), 1.0), ('dandelion', 3.0, 'meadow', (0.9, 0.5), 1.0),
        ('rooibos', 0.15, 'open', (0.4, 0.4), 3.0), ('stones', 0.3, 'scree', None, 3.0),
        ('shrubs', 0.05, 'edge', (0.4, 0.4), 3.0),
        ('pebbles', 10.0, 'scree', (1.4, 0.35), 0.25), ('pebbles', 8.0, 'beach', (1.0, 0.4), 0.25),
        ('pebbles', 2.5, 'path', (1.6, 0.5), 0.25),
    ],
}


def import_species(name):
    """Laadt de modellen van één soort (elk mesh = variant), met de voet op de oorsprong en echte maat."""
    from mathutils import Matrix
    spec = SPECIES[name]
    objs = []
    for asset in spec['assets']:
        try:
            path = ph_model(asset, '1k')
        except Exception as e:
            print('[TF] model niet beschikbaar:', asset, e, flush=True)
            continue
        before = set(bpy.data.objects)
        try:
            bpy.ops.import_scene.gltf(filepath=path)
        except Exception as e:
            print('[TF] import mislukt:', asset, e, flush=True)
            continue
        new = [o for o in bpy.data.objects if o not in before]
        bpy.context.view_layer.update()
        meshes = [o for o in new if o.type == 'MESH' and len(o.data.vertices)]
        for o in meshes:
            o.data = o.data.copy()
            o.data.transform(o.matrix_world)
            o.parent = None
            o.matrix_world.identity()
        # delen die elkaar overlappen (steel + bloem, stam + blad) horen bij één plant; losse stenen blijven apart
        boxes = []
        for o in meshes:
            co = np.empty(len(o.data.vertices) * 3, dtype=np.float32)
            o.data.vertices.foreach_get('co', co)
            co = co.reshape(-1, 3)
            boxes.append((co.min(0), co.max(0)))
        parent = list(range(len(meshes)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for i in range(len(meshes)):
            for j in range(i + 1, len(meshes)):
                (a0, a1), (b0, b1) = boxes[i], boxes[j]
                if a0[0] <= b1[0] and b0[0] <= a1[0] and a0[1] <= b1[1] and b0[1] <= a1[1]:
                    parent[find(i)] = find(j)
        groups = {}
        for i, o in enumerate(meshes):
            groups.setdefault(find(i), []).append(o)
        joined = []
        for grp in groups.values():
            if len(grp) > 1:
                bpy.ops.object.select_all(action='DESELECT')
                for o in grp:
                    o.select_set(True)
                bpy.context.view_layer.objects.active = grp[0]
                bpy.ops.object.join()
            joined.append(grp[0])
        for o in joined:
            n = len(o.data.vertices)
            if n == 0:
                continue
            co = np.empty(n * 3, dtype=np.float32)
            o.data.vertices.foreach_get('co', co)
            co = co.reshape(-1, 3)
            mn, mx = co.min(0), co.max(0)
            o.data.transform(Matrix.Translation((-(mn[0] + mx[0]) / 2, -(mn[1] + mx[1]) / 2, -mn[2])))
            if spec['plant']:
                for slot in o.material_slots:
                    m = slot.material
                    if m and not m.get('tf_leaf'):
                        leaf_translucency(m)
                        m['tf_leaf'] = True
            o.name = f'{name}_{len(objs):02d}'
            objs.append(o)
        keep = set(objs)
        for o in new:
            try:
                if o not in keep and o.type != 'MESH':
                    bpy.data.objects.remove(o)
            except ReferenceError:
                pass   # al opgegaan in een samengevoegd object
    if not objs:
        return None
    return make_asset('sp_' + name, objs)


def mask_field(ng, terms, x, y):
    """Vermenigvuldigt map-range(attribuut) voor alle termen -> veld 0..1."""
    out = None
    for i, (attr, lo, hi, inv) in enumerate(terms):
        mr = N(ng, 'ShaderNodeMapRange', x, y - i * 180); mr.clamp = True
        ng.links.new(named(ng, attr, 'FLOAT', x - 200, y - i * 180), mr.inputs['Value'])
        mr.inputs['From Min'].default_value = lo; mr.inputs['From Max'].default_value = hi
        if inv:
            mr.inputs['To Min'].default_value = 1.0; mr.inputs['To Max'].default_value = 0.0
        v = mr.outputs['Result']
        out = v if out is None else math_node(ng, 'MULTIPLY', out, v, x + 200, y - i * 180)
    return out


DISP_K = 1.0   # wordt in terrain_material gezet (heightScale / 30)


def follow_displacement(ng, points, normal, x, y):
    """Zet verspreide punten op het verplaatste oppervlak: dezelfde golvings-ruis als in het terreinmateriaal
    (Noise schaal 1.8, detail 6, x grass_d-demping). Anders zweven kleine stenen of zakken ze weg."""
    k = DISP_K
    nz = N(ng, 'ShaderNodeTexNoise', x, y)
    nz.inputs['Scale'].default_value = 1.8
    nz.inputs['Detail'].default_value = 6.0
    ng.links.new(N(ng, 'GeometryNodeInputPosition', x - 200, y).outputs[0], nz.inputs['Vector'])
    h = math_node(ng, 'MULTIPLY_ADD', nz.outputs['Fac'], 0.16 * k, x + 200, y)
    ng.nodes[-1].inputs[2].default_value = -0.08 * k
    keep = math_node(ng, 'MULTIPLY_ADD', named(ng, 'grass_d', 'FLOAT', x, y - 200), -0.92, x + 200, y - 200)
    ng.nodes[-1].inputs[2].default_value = 1.0
    h = math_node(ng, 'MULTIPLY', h, keep, x + 360, y)
    # rotsreliëf (zelfde functie als in het materiaal), benaderd met het rotsmasker zonder textuur-overgang
    rh, _ = rock_relief(ng, N(ng, 'GeometryNodeInputPosition', x - 200, y - 500).outputs[0], k, x, y - 500)
    rm = N(ng, 'ShaderNodeMapRange', x + 200, y - 350); rm.clamp = True
    rm.inputs['From Min'].default_value = 0.35; rm.inputs['From Max'].default_value = 0.65
    ng.links.new(named(ng, 'm_rock', 'FLOAT', x, y - 350), rm.inputs['Value'])
    h = math_node(ng, 'ADD', h, math_node(ng, 'MULTIPLY', rh, rm.outputs['Result'], x + 1300, y - 400), x + 1450, y)
    off = N(ng, 'ShaderNodeVectorMath', x + 520, y, operation='SCALE')
    ng.links.new(normal, off.inputs[0])
    ng.links.new(h, off.inputs['Scale'])
    sp = N(ng, 'GeometryNodeSetPosition', x + 700, y)
    ng.links.new(points, sp.inputs['Geometry'])
    ng.links.new(off.outputs['Vector'], sp.inputs['Offset'])
    return sp.outputs['Geometry']


def biome_layer(idx, terrain, cam, coll, spec, density, mask_name, patch, radius, F, scale_k, seed):
    """Eén verspreidlaag: punten op het terrein binnen beeld en straal, dichtheid = masker x vlekken x afstand."""
    ng = gn_new(f'TF_Biome_{idx:02d}_{coll.name}')
    go = N(ng, 'NodeGroupOutput', 1600, 0)
    ti = N(ng, 'GeometryNodeObjectInfo', -1400, 300); ti.transform_space = 'RELATIVE'
    ti.inputs['Object'].default_value = terrain
    ci = N(ng, 'GeometryNodeObjectInfo', -1400, -300); ci.transform_space = 'RELATIVE'
    ci.inputs['Object'].default_value = cam
    pos = N(ng, 'GeometryNodeInputPosition', -1400, -500)
    dist = N(ng, 'ShaderNodeVectorMath', -1200, -400, operation='DISTANCE')
    ng.links.new(pos.outputs[0], dist.inputs[0]); ng.links.new(ci.outputs['Location'], dist.inputs[1])
    # binnen de straal en in de kijkkegel (of vlakbij de camera)
    near = math_node(ng, 'LESS_THAN', dist.outputs['Value'], radius, -1000, -300)
    sub = N(ng, 'ShaderNodeVectorMath', -1200, -700, operation='SUBTRACT')
    ng.links.new(pos.outputs[0], sub.inputs[0]); ng.links.new(ci.outputs['Location'], sub.inputs[1])
    nrm = N(ng, 'ShaderNodeVectorMath', -1050, -700, operation='NORMALIZE')
    ng.links.new(sub.outputs[0], nrm.inputs[0])
    dot = N(ng, 'ShaderNodeVectorMath', -900, -700, operation='DOT_PRODUCT')
    ng.links.new(nrm.outputs[0], dot.inputs[0]); dot.inputs[1].default_value = tuple(F['fwd'])
    cone = math_node(ng, 'GREATER_THAN', dot.outputs['Value'], math.cos(min(F['half'] + math.radians(12), math.radians(89))), -750, -700)
    close = math_node(ng, 'LESS_THAN', dist.outputs['Value'], 3.0, -750, -850)
    sel = math_node(ng, 'MULTIPLY', near, math_node(ng, 'MAXIMUM', cone, close, -600, -750), -450, -400)
    # dichtheid: masker x globaal masker x vlekken x afname met afstand
    d = mask_field(ng, MASKS[mask_name] + GLOBAL_MASK, -1000, 200)
    if patch:
        pscale, thr = patch
        nz = N(ng, 'ShaderNodeTexNoise', -800, 500)
        nz.noise_dimensions = '4D'    # eerst 4D, dan bestaat de W-ingang (per laag een ander vlekkenpatroon)
        nz.inputs['Scale'].default_value = pscale
        nz.inputs['Detail'].default_value = 3.0
        nz.inputs['W'].default_value = seed * 0.37
        ng.links.new(pos.outputs[0], nz.inputs['Vector'])
        pm = N(ng, 'ShaderNodeMapRange', -600, 500); pm.clamp = True
        pm.inputs['From Min'].default_value = thr; pm.inputs['From Max'].default_value = thr + 0.12
        ng.links.new(nz.outputs[0], pm.inputs['Value'])
        d = math_node(ng, 'MULTIPLY', d, pm.outputs['Result'], -400, 300)
    fall = N(ng, 'ShaderNodeMapRange', -600, -150); fall.clamp = True
    ng.links.new(dist.outputs['Value'], fall.inputs['Value'])
    fall.inputs['From Min'].default_value = radius * 0.35; fall.inputs['From Max'].default_value = radius
    fall.inputs['To Min'].default_value = 1.0; fall.inputs['To Max'].default_value = 0.1
    d = math_node(ng, 'MULTIPLY', d, fall.outputs['Result'], -250, 100)
    d = math_node(ng, 'MULTIPLY', d, density, -100, 100)
    dp = N(ng, 'GeometryNodeDistributePointsOnFaces', 100, 200)
    dp.distribute_method = 'RANDOM'
    ng.links.new(ti.outputs['Geometry'], dp.inputs['Mesh'])
    ng.links.new(sel, dp.inputs['Selection'])
    ng.links.new(d, dp.inputs['Density'])
    dp.inputs['Seed'].default_value = seed
    # rotatie: rechtop met willekeurige draai, of mee met de helling (stenen, mos, takken)
    rz = N(ng, 'FunctionNodeRandomValue', 100, -200); rz.data_type = 'FLOAT'
    live(rz.inputs)[1].default_value = math.tau
    live(rz.inputs)[-1].default_value = seed + 1
    comb = N(ng, 'ShaderNodeCombineXYZ', 300, -200)
    ng.links.new(live(rz.outputs)[0], comb.inputs['Z'])
    e2r = N(ng, 'FunctionNodeEulerToRotation', 450, -200)
    ng.links.new(comb.outputs[0], e2r.inputs[0])
    rot = e2r.outputs[0]
    if spec['align']:
        rr = N(ng, 'FunctionNodeRotateRotation', 650, -100)
        rr.rotation_space = 'LOCAL'
        ng.links.new(dp.outputs['Rotation'], rr.inputs['Rotation'])
        ng.links.new(rot, rr.inputs['Rotate By'])
        rot = rr.outputs[0]
    rs = N(ng, 'FunctionNodeRandomValue', 650, -350); rs.data_type = 'FLOAT'
    live(rs.inputs)[0].default_value = spec['size'][0] * scale_k
    live(rs.inputs)[1].default_value = spec['size'][1] * scale_k
    live(rs.inputs)[-1].default_value = seed + 2
    # variant kiezen
    co = N(ng, 'GeometryNodeCollectionInfo', 650, 400); co.transform_space = 'ORIGINAL'
    co.inputs['Collection'].default_value = coll
    co.inputs['Separate Children'].default_value = True
    co.inputs['Reset Children'].default_value = True
    rv = N(ng, 'FunctionNodeRandomValue', 650, 150); rv.data_type = 'INT'
    live(rv.inputs)[0].default_value = 0
    live(rv.inputs)[1].default_value = max(0, len(coll.objects) - 1)
    live(rv.inputs)[-1].default_value = seed + 3
    iop = N(ng, 'GeometryNodeInstanceOnPoints', 1000, 200)
    pts = follow_displacement(ng, dp.outputs['Points'], dp.outputs['Normal'], 100, 700)
    ng.links.new(pts, iop.inputs['Points'])
    ng.links.new(co.outputs['Instances'], iop.inputs['Instance'])
    iop.inputs['Pick Instance'].default_value = True
    ng.links.new(live(rv.outputs)[0], iop.inputs['Instance Index'])
    ng.links.new(rot, iop.inputs['Rotation'])
    ng.links.new(live(rs.outputs)[0], iop.inputs['Scale'])
    # iets in de grond laten zakken zodat niets zweeft
    sp = N(ng, 'GeometryNodeTranslateInstances', 1250, 200)
    ng.links.new(iop.outputs['Instances'], sp.inputs['Instances'])
    sp.inputs['Translation'].default_value = (0, 0, -0.01 * scale_k / UNIT)
    try:
        sp.inputs['Local Space'].default_value = False
    except Exception:
        pass
    ng.links.new(sp.outputs['Instances'], go.inputs['Geometry'])
    me = bpy.data.meshes.new(f'Biome_{idx:02d}')
    ob = bpy.data.objects.new(f'BiomeScatter_{idx:02d}_{coll.name}', me)
    bpy.context.scene.collection.objects.link(ob)
    ob.modifiers.new('TF_Biome', 'NODES').node_group = ng
    try:
        ob.cycles.use_camera_cull = True
    except Exception:
        pass
    return ob


def build_biome(terrain, cam, S):
    b = S.get('biome', {})
    name = b.get('name', 'gemengd')
    amount = float(b.get('density', 1.0))
    if name not in BIOMES or amount <= 0.001:
        print('[TF] geen biome-verspreiding', flush=True)
        return
    base_r = S.get('grass', {}).get('radius', 50.0)
    scale_k = UNIT * S.get('treeSize', 1.0)
    F = view_frustum(cam, S)
    colls = {}
    n = 0
    for i, (sp, dens, mask, patch, rmul) in enumerate(BIOMES[name]):
        if sp not in colls:
            progress(f'Biome "{name}": {sp} laden', 55)
            colls[sp] = import_species(sp)
        if colls[sp] is None:
            continue
        biome_layer(i, terrain, cam, colls[sp], SPECIES[sp], dens * amount, mask, patch,
                    base_r * rmul, F, scale_k, 101 + i * 17)
        n += 1
    print(f'[TF] biome "{name}": {n} lagen, {len([c for c in colls.values() if c])} soorten', flush=True)


# ---------------------------------------------------------------- camera en render
def build_camera(S):
    c = S['camera']
    cd = bpy.data.cameras.new('Camera')
    cd.sensor_fit = 'VERTICAL'
    cd.angle_y = math.radians(c['fov'])
    cd.clip_start = 0.02
    cd.clip_end = 5000
    ob = bpy.data.objects.new('Camera', cd)
    loc = B(c['pos'])
    ob.location = loc
    ob.rotation_euler = (B(c['target']) - loc).to_track_quat('-Z', 'Y').to_euler()
    bpy.context.scene.collection.objects.link(ob)
    bpy.context.scene.camera = ob
    return ob


def setup_render(S):
    sc = bpy.context.scene
    r = S['render']
    sc.render.engine = 'CYCLES'
    device = 'CPU'
    # Voorkeursapparaat: scene.json render.device > bridge/config.json "device" > CUDA.
    # CUDA bouwt de BVH op de CPU en vraagt minder piekgeheugen op de GPU dan OptiX;
    # OptiX is meestal sneller bij het samplen (RT-cores), maar loopt eerder vol bij zware scènes.
    want = str(r.get('device') or read_config().get('device') or 'CUDA').upper()
    order = [] if want == 'CPU' else [want] + [t for t in ('OPTIX', 'CUDA', 'HIP', 'ONEAPI', 'METAL') if t != want]
    try:
        prefs = bpy.context.preferences.addons['cycles'].preferences
        for t in order:
            try:
                prefs.compute_device_type = t
            except Exception:
                continue
            if hasattr(prefs, 'refresh_devices'):
                prefs.refresh_devices()
            else:
                prefs.get_devices()
            gpus = [d for d in prefs.devices if d.type != 'CPU']
            if gpus:
                for d in prefs.devices:
                    d.use = d.type != 'CPU' or False
                sc.cycles.device = 'GPU'
                device = t
                break
    except Exception as e:
        print('[TF] GPU-instelling mislukt:', e)
    if device == 'CPU' and want != 'CPU':
        print('[TF] Geen bruikbare GPU gevonden. Werk de NVIDIA/AMD-driver bij voor (veel) snellere renders.', flush=True)
    print('[TF] render-apparaat:', device, flush=True)
    cy = sc.cycles

    def setc(name, value):
        if hasattr(cy, name):
            try:
                setattr(cy, name, value)
            except Exception as e:
                print(f'[TF] {name} niet gezet: {e}', flush=True)

    cy.samples = int(r.get('samples', 128))
    cy.use_adaptive_sampling = True
    setc('adaptive_threshold', 0.01 if Q['bounces'] >= 12 else 0.02)
    # Path tracing: genoeg lichtkaatsingen voor zacht indirect licht onder bomen, in dalen en door water/bladeren
    b = Q['bounces']
    setc('max_bounces', b)
    setc('diffuse_bounces', max(3, b // 3))
    setc('glossy_bounces', max(3, b // 3))
    setc('transmission_bounces', max(4, b // 2))
    setc('transparent_max_bounces', 24)       # genoeg voor lagen gras/bladeren met alpha; 64 kostte veel tijd
    setc('volume_bounces', 1 if b >= 12 else 0)
    setc('sample_clamp_indirect', 8.0)        # geen 'vuurvliegjes' (felle losse pixels)
    setc('blur_glossy', 0.5)
    setc('use_light_tree', True)              # efficiënte zon + lucht-belichting
    setc('caustics_reflective', False)
    setc('caustics_refractive', b >= 16)
    # Path guiding (alleen CPU): leert waar het licht vandaan komt -> veel minder ruis in schaduwrijke delen
    if device == 'CPU':
        setc('use_guiding', True)
        setc('use_surface_guiding', True)
        setc('use_volume_guiding', True)
    # Denoiser met albedo + normalen: scherp detail, geen ruis
    cy.use_denoising = True
    setc('denoiser', 'OPENIMAGEDENOISE')
    setc('denoising_input_passes', 'RGB_ALBEDO_NORMAL')
    setc('denoising_prefilter', 'ACCURATE')
    setc('denoising_quality', 'HIGH')
    setc('denoising_use_gpu', device != 'CPU')
    # Adaptieve onderverdeling van het terrein
    # De fijnheid staat al op de modifier (adaptive_pixel_size). Cycles vermenigvuldigt die met de
    # scène-dicing_rate, dus die moet 1.0 blijven: anders werd 0.7 px effectief 0.49 px (~2x zoveel driehoeken).
    setc('dicing_rate', 1.0)
    setc('offscreen_dicing_scale', 8.0)
    setc('max_subdivisions', 8)               # 512-raster op 160 m: 2^8 per patch = ~1 mm, ruim genoeg
    try:
        bpy.context.view_layer.cycles.denoising_store_passes = False
    except Exception:
        pass
    if hasattr(sc.cycles, 'volume_step_rate'):
        sc.cycles.volume_step_rate = 8.0
    if hasattr(sc.cycles, 'volume_max_steps'):
        sc.cycles.volume_max_steps = 64
    setc('dicing_camera', sc.camera)
    # Cycles camera culling: instanties buiten beeld (plus kleine marge) niet in de BVH
    try:
        sc.render.use_simplify = True
        sc.cycles.use_camera_cull = True
        sc.cycles.camera_cull_margin = 0.1
        for ob in sc.objects:
            if ob.name.startswith(('Scatter_', 'GrassScatter')):
                ob.cycles.use_camera_cull = True
        print('[TF] camera culling aan', flush=True)
    except Exception as e:
        print('[TF] camera culling niet beschikbaar:', e, flush=True)
    sc.render.resolution_x = int(r['width'])
    sc.render.resolution_y = int(r['height'])
    sc.render.resolution_percentage = 100
    for vt in ('AgX', 'Filmic'):
        try:
            sc.view_settings.view_transform = vt
            break
        except Exception:
            pass
    for look in ('AgX - Medium High Contrast', 'Medium High Contrast', 'AgX - Base Contrast'):
        try:
            sc.view_settings.look = look
            break
        except Exception:
            pass
    sc.view_settings.exposure = S.get('exposure', 0.0)
    sc.render.image_settings.file_format = 'PNG'
    sc.render.filepath = os.path.join(JOB, 'result.png')
    return device


def main():
    with open(os.path.join(JOB, 'scene.json'), encoding='utf-8-sig') as f:
        S = json.load(f)
    progress('Scène opbouwen', 2)
    q = S.get('quality', {})
    Q.update(QUALITY.get(q.get('level', 'high'), QUALITY['high']))
    Q.update({k: v for k, v in q.items() if k in Q})
    print('[TF] kwaliteit:', q.get('level', 'high'), Q, flush=True)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    try:
        import addon_utils
        addon_utils.enable('io_scene_gltf2', default_set=True)
    except Exception:
        pass
    os.makedirs(CACHE, exist_ok=True)

    progress('Terrein bouwen', 5)
    terrain = build_terrain(S)
    progress('Water, lucht en zon', 30)
    build_water(S)
    build_world_and_sun(S)
    build_haze(S)
    cam = build_camera(S)

    progress('Bomen en planten importeren', 40)
    assets = {}
    assets.update(import_tree_assets(S))
    assets.update(import_ferns())
    assets.update(build_flowers())
    assets.update(build_boulder())
    clump = build_grass_clump(S.get('treeSize', 1.0))

    progress('Vegetatie verspreiden', 60)
    missing = []
    F = view_frustum(cam, S)
    for key, b64 in S.get('instances', {}).items():
        if key in assets:
            scatter_points(key, f32(b64), assets[key], F)
        else:
            missing.append(key)
    if missing:
        print('[TF] geen asset voor:', missing)
    grass_scatter(terrain, clump, cam, S)
    try:
        build_biome(terrain, cam, S)
    except Exception:
        print('[TF] biome-verspreiding mislukt, render gaat door zonder:\n' + traceback.format_exc(), flush=True)

    device = setup_render(S)
    if S['render'].get('saveBlend', True):
        progress('Blend-bestand opslaan', 68)
        bpy.ops.wm.save_as_mainfile(filepath=os.path.join(JOB, 'scene.blend'))
    progress(f'Renderen met Cycles ({device})', 70)
    import re
    last = {'s': -1}

    def on_stats(stats):  # Blender 5.x schrijft samples niet meer naar de log; zelf doorgeven
        m = re.search(r'Sample (\d+)/(\d+)', stats or '')
        if m and int(m.group(1)) != last['s']:
            last['s'] = int(m.group(1))
            print(f'[TF] Sample {m.group(1)}/{m.group(2)}', flush=True)
    bpy.app.handlers.render_stats.append(on_stats)
    bpy.ops.render.render(write_still=True)
    progress('Klaar', 100)


try:
    main()
except Exception:
    tb = traceback.format_exc()
    if 'out of GPU' in tb or 'out of memory' in tb.lower():
        tb = ('Te weinig geheugen op de videokaart voor deze scène.\n'
              'Probeer: een lagere kwaliteit (Hoog i.p.v. Ultra), minder gras/biome-dichtheid, '
              'of zet in bridge/config.json "device": "CUDA" (OptiX vraagt meer piekgeheugen).\n\n') + tb
    print(tb, flush=True)
    with open(os.path.join(JOB, 'error.txt'), 'w', encoding='utf-8') as f:
        f.write(tb)
    sys.exit(1)
