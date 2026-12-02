"""Build the shared Studio sample and README animation from the same DXF revisions."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import ezdxf
from PIL import Image, ImageDraw
from build_showcase_media import SRC_ROOT, SHOWCASE_DIR, _load_font
from cad_skill_core.process.journal import build_process_journal
from cad_skill_core.revision.nl_revise import execute_nl_region_revision


def build(work: Path) -> None:
    assets = SRC_ROOT / 'cad_skill_core/web_assets/assets/flange-redline'
    assets.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new('R2010', units=4)
    msp = doc.modelspace()
    groups = []
    for name in ('CENTER', 'OUTLINE', 'FLANGE_BOLTS', 'DIM'):
        doc.layers.new(name)

    def record(key, title, entities):
        groups.append(dict(key=key, title=title, handles=[e.dxf.handle for e in entities]))

    record('axes', '定位节圆与中心线', [
        msp.add_line((-67, 0), (67, 0), dxfattribs={'layer': 'CENTER'}),
        msp.add_line((0, -67), (0, 67), dxfattribs={'layer': 'CENTER'}),
        msp.add_circle((0, 0), 42, dxfattribs={'layer': 'CENTER'}),
    ])
    record('outline', '画外圆与中心孔', [
        msp.add_circle((0, 0), r, dxfattribs={'layer': 'OUTLINE'}) for r in (60, 18)
    ])
    centers = [(42, 0), (0, 42), (-42, 0), (0, -42)]
    holes = [msp.add_circle(c, 6, dxfattribs={'layer': 'FLANGE_BOLTS'}) for c in centers]
    record('holes', '均布四个安装孔', holes)
    dims = []
    for center in centers:
        dim = msp.add_diameter_dim(center=center, radius=6, angle=35,
                                   dxfattribs={'layer': 'DIM'}, override={'dimtxt': 2.2, 'dimasz': 1.0})
        dim.render()
        dims.append(dim.dimension)
    record('dimensions', '标注各孔直径', dims)

    source = assets / 'flange.dxf'
    doc.saveas(source)
    journal = build_process_journal(source, groups, domain='mechanical_2d', generator='flange-redline')
    (assets / 'journal.json').write_text(json.dumps(journal, ensure_ascii=False, indent=2) + '\n')
    handles = [h.dxf.handle for h in holes]
    result = execute_nl_region_revision(source, work, '把安装孔直径改为18 mm', candidate_handles=handles)
    baseline = ezdxf.readfile(source)
    revised = ezdxf.readfile(result['output_path'])
    for h in handles:
        assert revised.entitydb[h].dxf.radius == 9
        assert revised.entitydb[h].dxf.center == baseline.entitydb[h].dxf.center
    for d in dims:
        assert abs(revised.entitydb[d.dxf.handle].get_measurement() - 18) < 1e-6
    render_animation(baseline, revised, handles)


def render_animation(before, after, handles):
    stages = [
        ('定位', '画中心线和 Ø84 节圆', 'Locate the pitch circle'),
        ('制图', '绘制 Ø120 外圆与 Ø36 内孔', 'Draw the rim and bore'),
        ('布孔', '在节圆上均布四个 Ø12 安装孔', 'Place four holes'),
        ('批注', '圈选右孔：这四个安装孔都改到 Ø18', 'Mark one hole and request a group edit'),
        ('预览', '核对四个高亮孔，再应用修改', 'Review the four selected holes'),
        ('复核', '重读修订 DXF：四孔 Ø18，孔心位置一致', 'Reopen the revised DXF and measure'),
    ]
    frames = []
    for index, (label, caption, en) in enumerate(stages):
        img = Image.new('RGB', (800, 430), '#f5f5ef')
        draw = ImageDraw.Draw(img)
        draw.text((26, 18), '连接法兰  /  FLANGE', fill='#203e40', font=_load_font(18, True))
        draw.text((587, 20), f'{index+1:02d} / 06    {label}', fill='#176c65', font=_load_font(16))
        cx, cy, scale = 365, 203, 2.15
        def pt(x, y):
            return cx + scale*x, cy - scale*y
        def ring(x, y, radius, color, width=2):
            draw.ellipse((*pt(x-radius, y+radius), *pt(x+radius, y-radius)), outline=color, width=width)
        doc = after if index == 5 else before
        for ent in doc.modelspace():
            layer = ent.dxf.layer
            if layer == 'DIM' or (layer == 'OUTLINE' and index < 1) or (layer == 'FLANGE_BOLTS' and index < 2):
                continue
            color = '#92a4a1' if layer == 'CENTER' else '#203c40'
            if ent.dxftype() == 'LINE':
                draw.line([pt(ent.dxf.start.x, ent.dxf.start.y), pt(ent.dxf.end.x, ent.dxf.end.y)], fill=color)
            elif ent.dxftype() == 'CIRCLE':
                x, y = ent.dxf.center.x, ent.dxf.center.y
                r = ent.dxf.radius
                ring(x, y, r, color, 1 if layer == 'CENTER' else 3)
                if layer == 'FLANGE_BOLTS' and (index == 4 or (index == 3 and ent.dxf.handle == handles[0])):
                    ring(x, y, r+3, '#ac503d')
                if index == 5 and ent.dxf.handle in handles:
                    ring(x, y, before.entitydb[ent.dxf.handle].dxf.radius, '#bd7260', 1)
        if index >= 2:
            ref = doc.entitydb[handles[0]].dxf
            x, y = ref.center.x, ref.center.y
            draw.line([pt(x+ref.radius, y), (502, 164), (610, 164)], fill='#657d79', width=2)
            draw.text((515, 139), f'4 × Ø{2*ref.radius:g}', font=_load_font(18), fill='#203c40')
        draw.line((25, 358, 775, 358), fill='#cad2cc')
        draw.text((26, 365), caption, font=_load_font(21, True), fill='#203c40')
        draw.text((27, 399), en, font=_load_font(14), fill='#536a67')
        frames.append(img)
    frames[0].save(SHOWCASE_DIR / 'flange-redline.gif', save_all=True, append_images=frames[1:],
                   duration=[1350, 1600, 2200, 2600, 2100, 3000], loop=0, disposal=2)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='Build the Studio flange redline DXF sample and showcase GIF.')
    parser.parse_args()
    with TemporaryDirectory() as tmp:
        build(Path(tmp))
