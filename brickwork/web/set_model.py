"""Prepare a local LDraw model for the browser viewer."""
from collections import Counter, defaultdict
from pathlib import Path
import re

# Keep expanded geometry small enough for a phone and cap the work per request.
MAX_INSTANCES = 3000
MAX_TRIANGLES = 500_000


def source(root, set_number):
    """Model files and the LDraw library are installed by the server owner."""
    if not re.fullmatch(r'[A-Za-z0-9]+-[0-9]+', set_number or ''):
        return None
    library = root / 'data' / 'ldraw'
    models = root / 'data' / 'models'
    for extension in ('.mpd', '.ldr'):
        path = models / (set_number + extension)
        if (path.resolve().is_relative_to(models.resolve()) and path.is_file()
                and (library / 'LDConfig.ldr').is_file()):
            return path, library
    return None


def scene(path: Path, library: Path):
    """Return triangle vertices, material colors, and a parts list for each authored step."""
    import numpy as np

    from ..ldraw3d.colour import read_ldraw_text
    from ..ldraw3d.load import load
    from ..ldraw3d.mesh import meshes

    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError('This model is too large for the viewer.')
    model = load(path, library)
    if len(model.inst) > MAX_INSTANCES:
        raise ValueError('This model has too many pieces for the viewer.')
    geometry = meshes(model, library)
    colours = model.loader.lib
    steps = defaultdict(lambda: defaultdict(list))
    part_counts = defaultdict(Counter)
    triangles = 0
    for part_index, colour, step, _, _, matrix, mirrored in model.inst:
        name = model.parts[part_index]
        mesh = geometry.get((name, colour, mirrored))
        if not mesh:
            continue
        part_counts[step][name, colour] += 1
        for material_code, group in mesh.groups.items():
            triangles += group.indices.size // 3
            if triangles > MAX_TRIANGLES:
                raise ValueError('This model has too much detail for the viewer.')
            vertices = group.positions[group.indices.reshape(-1)]
            transformed = vertices @ matrix[:3, :3].T + matrix[:3, 3]
            steps[step][material_code].append(transformed)
    if not steps:
        raise ValueError('This model contains no renderable pieces.')

    def colour_info(code):
        material = colours.get(code)
        if not material:
            return 'Color ' + str(code), [0.65, 0.65, 0.65]
        srgb = [12.92 * channel if channel <= 0.0031308 else 1.055 * channel ** (1 / 2.4) - 0.055
                for channel in material.rgb]
        return material.name.replace('_', ' '), srgb

    result = []
    for step, materials in sorted(steps.items()):
        groups = [{'rgb': colour_info(code)[1], 'vertices': np.concatenate(chunks).round(3).ravel().tolist()}
                  for code, chunks in materials.items()]
        parts = [{'name': name, 'color': colour_info(code)[0], 'count': count}
                 for (name, code), count in sorted(part_counts[step].items())]
        result.append({'groups': groups, 'parts': parts})
    header = read_ldraw_text(path).splitlines()[:32]
    credits = [line.removeprefix('0 ').strip() for line in header
               if line.startswith(('0 Author:', '0 !LICENSE '))]
    return {'steps': result, 'partial': bool(model.warnings), 'credits': credits}
