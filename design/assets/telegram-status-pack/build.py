"""Build companion-inspired Telegram vector emoji and previews.

Rendering dependencies: Pillow, rlottie-python. No network or bot credentials.
"""
import gzip
import json
import math
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from PIL import Image, ImageDraw, ImageFont
from rlottie_python import LottieAnimation

ROOT = Path(__file__).resolve().parent
STATES = [
    ('idle', 'Ready', '🙂'), ('thinking', 'Thinking', '🤔'),
    ('typing', 'Writing', '✍️'), ('searching', 'Searching', '🔍'),
    ('working', 'Working', '⚙️'), ('done', 'Done', '✅'),
    ('error', 'Needs attention', '⚠️'), ('waiting', 'Waiting', '⏳'),
]
FPS, FRAMES = 60, 180


def fixed(value):
    return {'a': 0, 'k': value}


def animated(fn):
    values = [fn(f / FRAMES) for f in range(0, FRAMES + 1, 3)]
    if all(v == values[0] for v in values):
        return fixed(values[0])
    keys = []
    for i, value in enumerate(values):
        key = {'t': i * 3, 's': value}
        if i < len(values) - 1:
            key.update(e=values[i + 1], o={'x': [0.333], 'y': [0.333]},
                       i={'x': [0.667], 'y': [0.667]})
        keys.append(key)
    return {'a': 1, 'k': keys}


def layer(name, position, size, color, radius=32, opacity=lambda t: 100):
    opacity_property = animated(lambda t: [opacity(t)])
    if not opacity_property['a']:
        opacity_property['k'] = opacity_property['k'][0]
    return {'ty': 4, 'nm': name, 'ip': 0, 'op': FRAMES, 'st': 0,
            'ks': {'o': opacity_property, 'r': fixed(0),
                   'p': animated(lambda t: [*position(t), 0]),
                   'a': fixed([0, 0, 0]), 's': fixed([100, 100, 100])},
            'shapes': [
                {'ty': 'rc', 'd': 1, 'p': fixed([0, 0]),
                 's': animated(size), 'r': fixed(radius)},
                {'ty': 'fl', 'c': fixed(color), 'o': fixed(100), 'r': 1},
            ]}


def wave(t, phase=0):
    return math.sin(2 * math.pi * (t + phase))


def eye(state, side, t):
    x, y, w, h = 165 + side * 182, 232, 104, 154
    if state == 'idle':
        x += 9 * wave(t)
        h *= 1 - .91 * math.exp(-((t - .72) / .035) ** 2)
    elif state == 'thinking':
        x += 15 * (1 - math.cos(2 * math.pi * t)) / 2
        y -= 18 * (1 - math.cos(2 * math.pi * t)) / 2
        h = (120 if side == 0 else 160) + 4 * wave(t)
    elif state == 'typing':
        h = 88 + 12 * wave(t * 3, side * .2)
    elif state == 'searching':
        x += 42 * wave(t)
        h = 140
    elif state == 'working':
        h = 74 + 10 * wave(t * 2)
        y += 5 * wave(t * 2)
    elif state == 'done':
        h = 42
        y = 220 - 24 * (1 - math.cos(2 * math.pi * t)) / 2
    elif state == 'error':
        h = 172 if side else 116
        x += 10 * wave(t * 4) * (.5 + .5 * math.cos(2 * math.pi * t))
    elif state == 'waiting':
        h = 34 + 8 * (1 + wave(t))
        y = 248 + 6 * wave(t)
    return x, y, w, h


def make(state, variant):
    color = [0, 0, 0, 1] if variant == 'adaptive' else [124/255, 88/255, 244/255, 1]
    accent = color if variant == 'adaptive' else [185/255, 168/255, 1, 1]
    layers = []
    for side in (0, 1):
        layers.append(layer('companion-eye-' + str(side),
                            lambda t, s=side: eye(state, s, t)[:2],
                            lambda t, s=side: list(eye(state, s, t)[2:]), color, 52))
    if state in ('typing', 'thinking', 'waiting'):
        for j in range(3):
            layers.append(layer('dot-' + str(j),
                lambda t, j=j: (196 + j*60, 368 - (12 * max(0, wave(t*2, -j/3)) if state == 'typing' else 0)),
                lambda t: [22, 22], accent, 11,
                lambda t, j=j: 25 + 75 * (.5 + .5 * wave(t*2, -j/3))))
    if state == 'working':
        for j in range(5):
            layers.append(layer('work-bar-' + str(j), lambda t, j=j: (156+j*50, 366),
                lambda t, j=j: [24, 18 + 44 * (.5+.5*wave(t*2, -j/5))], accent, 12))
    if state == 'searching':
        layers.append(layer('scan-track', lambda t: (256, 368), lambda t: [240, 9], accent, 4, lambda t: 25))
        layers.append(layer('scan-dot', lambda t: (256+108*wave(t), 368), lambda t: [24, 24], color, 12))
    if state == 'done':
        # A polygon path avoids Telegram's unsupported parametric star shape.
        path = {'v': [[-10,0],[-2,12],[18,-15],[27,-7],[-2,29],[-20,8]],
                'i': [[0,0]]*6, 'o': [[0,0]]*6, 'c': True}
        tick = layer('check', lambda t: (256, 355), lambda t: [0,0], accent)
        tick['shapes'][0] = {'ty':'sh','ks':fixed(path)}
        tick['ks']['s'] = animated(lambda t: [190+10*wave(t),190+10*wave(t),100])
        layers.append(tick)
    if state == 'error':
        layers.append(layer('attention-stem', lambda t:(256,352), lambda t:[16,38], color, 8))
        layers.append(layer('attention-dot', lambda t:(256,389), lambda t:[17,17], color, 8))
    return {'v':'5.7.4','tgs':1,'fr':FPS,'ip':0,'op':FRAMES,'w':512,'h':512,
            'nm':f'Aelys {state} {variant}','ddd':0,'assets':[], 'layers':layers}


def main():
    rendered = {}
    manifest = []
    for variant in ('adaptive', 'violet'):
        folder = ROOT / variant
        folder.mkdir(exist_ok=True)
        for state, label, emoji in STATES:
            data = make(state, variant)
            source = json.dumps(data, separators=(',', ':'))
            (folder / f'{state}.json').write_text(source)
            tgs = gzip.compress(source.encode(), mtime=0)
            assert len(tgs) < 64 * 1024
            (folder / f'{state}.tgs').write_bytes(tgs)
            animation = LottieAnimation(data=source)
            frames = [animation.render_pillow_frame(f, width=128, height=128) for f in range(0, FRAMES, 3)]
            assert all(im.getbbox() is not None for im in frames)
            rendered[(variant, state)] = frames
            frames[0].save(folder / f'{state}.png')
            manifest.append({'state':state,'label':label,'emoji':emoji,'variant':variant,
                             'file':f'{variant}/{state}.tgs','bytes':len(tgs),
                             'custom_emoji_id':None})
    (ROOT / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    font_path = '/System/Library/Fonts/Helvetica.ttc'
    title_font = ImageFont.truetype(font_path, 25)
    label_font = ImageFont.truetype(font_path, 17)
    frames = []
    for f in range(60):
        board = Image.new('RGB', (1040, 620), '#101722')
        draw = ImageDraw.Draw(board)
        draw.text((30,20), 'AELYS / Companion status', font=title_font, fill='#eeeafa')
        draw.text((30,58), '8 loops  /  violet + adaptive  /  Telegram emoji', font=label_font, fill='#a9a9be')
        for i,(state,label,_) in enumerate(STATES):
            x,y = 24 + (i%4)*254, 104+(i//4)*242
            draw.rounded_rectangle((x,y,x+238,y+222),radius=20,fill='#1c2634')
            board.paste(rendered[('violet',state)][f],(x+55,y+4),rendered[('violet',state)][f])
            draw.text((x+16,y+135),label,font=label_font,fill='#f4f1ff')
            # Inline emoji at practical chat size, adaptive rendered as white.
            icon = rendered[('adaptive',state)][f].resize((32,32),Image.Resampling.LANCZOS)
            white = Image.new('RGBA',icon.size,'#f3f3f6')
            white.putalpha(icon.getchannel('A'))
            board.paste(white,(x+14,y+173),white)
            draw.text((x+54,y+180),label+'…',font=label_font,fill='#cbd1dc')
        frames.append(board)
    frames[0].save(ROOT/'preview.png')
    frames[0].save(ROOT/'preview.gif',save_all=True,append_images=frames[1:],duration=50,loop=0,optimize=False)
    with ZipFile(ROOT/'aelys-status-pack.zip','w',ZIP_DEFLATED) as archive:
        for folder in ('adaptive','violet'):
            for path in sorted((ROOT/folder).glob('*.tgs')):
                archive.write(path,path.relative_to(ROOT))
        for name in ('manifest.json','README.md'):
            if (ROOT/name).exists():
                archive.write(ROOT/name,name)
    report = {'assets':len(manifest),'fps':FPS,'duration_seconds':FRAMES/FPS,
              'max_tgs_bytes':max(m['bytes'] for m in manifest),
              'rendered_frames':16*60, 'telegram_upload_tested':False}
    (ROOT/'validation.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(report))


if __name__ == '__main__':
    main()
