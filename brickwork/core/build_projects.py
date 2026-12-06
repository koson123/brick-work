"""Build plans connect pick lists to loose stock without changing it until completion."""
from collections import Counter, defaultdict
from csv import DictReader
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import uuid

from ..store4 import found_copy
from ..store4.audit import OPERATION_KEY
from . import build_scout, collection, gaps, items, pull_list, reservations, set_scoring, stock
from .admin import origin
from .transaction import transaction


def _key(identifier):
    return reservations.PREFIX + identifier


def load(db, identifier):
    row = db.execute('SELECT value FROM main.setting WHERE key=?', (_key(identifier),)).fetchone()
    if row is None:
        raise ValueError('Build plan is unavailable.')
    return json.loads(row[0])


def listing(db):
    return [json.loads(row[0]) for row in db.execute("SELECT value FROM main.setting WHERE key GLOB 'build-plan:*' ORDER BY rowid DESC")]


def at_bin(db, storage_id):
    """Active build plans with a reservation stored in this bin."""
    return [json.loads(row[0]) for row in db.execute("""
        SELECT value FROM main.setting AS plan
        WHERE plan.key GLOB 'build-plan:*' AND json_extract(value, '$.status') = 'active'
        AND EXISTS (
            SELECT 1 FROM json_each(plan.value, '$.picks') AS pick
            JOIN main.stock s ON s.id = pick.key AND s.archived_at IS NULL
            LEFT JOIN main.lot lot ON lot.id = s.lot_id AND lot.archived_at IS NULL
            LEFT JOIN main.storage location ON location.id = s.storage_id AND location.archived_at IS NULL
            WHERE COALESCE(location.id, lot.storage_id) = ?
        )
        ORDER BY plan.rowid DESC
    """, (storage_id,))]


def _save(db, plan):
    db.execute('INSERT OR REPLACE INTO main.setting(key, value) VALUES (?, ?)', (_key(plan['id']), json.dumps(plan)))


def official(db, item_id):
    catalogue = build_scout.scout_for(db)
    if item_id in catalogue.nested:
        raise ValueError('Saving a build plan for a set with separate sub-sets is unavailable.')
    label = items.labels(db, [(item_id, None)]).get((item_id, None))
    if label is None or label.kind != 'set':
        raise ValueError('Choose a set.')
    requirements = [(*set_scoring.unkey(key), need) for key, need, _ in pull_list._entries(catalogue, item_id)]
    return label.name or label.number, requirements


def import_parts(db, source):
    """Read Rebrickable parts CSV using exact part numbers and Rebrickable colour IDs."""
    if len(source) > 400_000:
        raise ValueError('Choose a parts list smaller than 400 KB.')
    reader = DictReader(StringIO(source.lstrip('\ufeff')))
    if not {'Part', 'Color', 'Quantity'} <= set(reader.fieldnames or ()):
        raise ValueError('Use a Rebrickable CSV with Part, Color, and Quantity headers.')
    found = Counter()
    for number, row in enumerate(reader, start=2):
        if number > 4001:
            raise ValueError('A plan can contain up to 4,000 CSV lines.')
        part = (row.get('Part') or '').strip()
        colour = (row.get('Color') or '').strip()
        amount = (row.get('Quantity') or '').strip()
        if not part or len(part) > 80 or not amount.isascii() or not amount.isdigit() or len(amount) > 5 or not int(amount):
            raise ValueError(f'Line {number} needs a part number and a positive quantity.')
        match = db.execute("""SELECT id FROM catalogue.item WHERE kind='part'
                           AND born_provider='rebrickable' AND born_key=? COLLATE NOCASE AND retired_at IS NULL""", (part,)).fetchone()
        color_id = db.execute("SELECT id FROM catalogue.color WHERE born_key=? AND retired_at IS NULL", (colour,)).fetchone()
        if match is None or color_id is None:
            raise ValueError(f'Line {number} contains an unknown Rebrickable part or color.')
        found[match[0], color_id[0]] += int(amount)
    if not found:
        raise ValueError('The parts list is empty.')
    return [(item, colour, qty) for (item, colour), qty in found.items()]


def import_model(db, source, suffix):
    """Resolve the actual instances in an LDraw model to inventory requirements."""
    from ..ldraw3d.load import load
    from ..store4.ldraw import Resolver
    from .media import media_root

    if suffix not in ('.ldr', '.mpd') or len(source) > 400_000:
        raise ValueError('Choose an LDraw .ldr or .mpd file smaller than 400 KB.')
    library = media_root(db) / 'data' / 'ldraw'
    resolver = Resolver(db)
    if not (library / 'LDConfig.ldr').is_file() or not resolver.available():
        raise ValueError('Install the LDraw parts library and refresh the Brick Work catalog, or import a Rebrickable CSV.')
    with TemporaryDirectory(prefix='brickwork-model-') as temp:
        model_file = Path(temp) / ('build' + suffix)
        model_file.write_bytes(source)
        model = load(model_file, library, max_nodes=20_000)
    if model.loader.missing:
        raise ValueError('The model refers to missing LDraw files. Update the parts library or use a parts CSV.')
    found = Counter()
    unresolved = set()
    for part, colour, *_ in model.inst:
        number = model.parts[part]
        match = resolver.resolve(number, colour)
        if match.item_id is None or match.color_id is None or match.printed:
            unresolved.add(f'{number} (color {colour})')
        else:
            found[match.item_id, match.color_id] += 1
    if unresolved:
        examples = ', '.join(sorted(unresolved)[:4])
        raise ValueError(f'{len(unresolved)} part/color combinations need a catalog match: {examples}. Use a reviewed parts CSV.')
    if not found:
        raise ValueError('The model has no countable parts.')
    return [(item, colour, quantity) for (item, colour), quantity in sorted(found.items())]


def _planned_picks(db, needs, sources, previous=None):
    remaining = Counter({(item, colour): qty for item, colour, qty in needs})
    previous = previous or {}
    picks = {}
    sources = build_scout.stock_rows(db, **sources)
    sources.sort(key=lambda row: (row['id'] not in previous, -row['have'], row['id']))
    for row in sources:
        key = row['item_id'], row['color_id']
        quantity = min(remaining[key], row['have'])
        if quantity:
            old = previous.get(row['id'], {})
            picked = old.get('picked', 0) if key == (old.get('item_id'), old.get('color_id')) else 0
            picks[row['id']] = dict(quantity=quantity, picked=min(quantity, picked), item_id=key[0], color_id=key[1])
            remaining[key] -= quantity
    return picks


def preview(db, item_id, sources):
    name, needs = official(db, item_id)
    return dict(item_id=item_id, name=name, needs=needs, sources=sources, status='preview',
                picks=_planned_picks(db, needs, sources))


def start(db, *, item_id=None, title=None, parts=None, imported=None, sources=None):
    sources = sources or {}
    if item_id is not None:
        name, needs = official(db, item_id)
    else:
        name, needs = title, imported if imported is not None else import_parts(db, parts or '')
    name = (name or '').strip()
    if not name or len(name) > 200:
        raise ValueError('Enter a build name up to 200 characters.')
    with transaction(db):
        for active in listing(db):
            if (active['status'] == 'active' and active['item_id'] == item_id
                    and active['name'] == name and active['needs'] == [list(line) for line in needs] and active['sources'] == sources):
                return active['id']
        plan = dict(id=uuid.uuid4().hex, item_id=item_id, name=name, needs=needs, sources=sources, status='active',
                    picks=_planned_picks(db, needs, sources))
        _save(db, plan)
    return plan['id']


def _remaining(plan):
    needed = Counter({(item, colour): qty for item, colour, qty in plan['needs']})
    for pick in plan['picks'].values():
        needed[pick['item_id'], pick['color_id']] -= pick['quantity']
    return +needed


def view(db, plan):
    """Decorate reserved rows with current location and unavailable pieces with catalog names."""
    rows = [dict(row) for row in db.execute("""
        SELECT s.id, COALESCE(location.name, lot_storage.name, 'No bin assigned') AS location, lot.name AS lot_name,
               COALESCE(location.id, lot_storage.id) AS storage_id
        FROM main.stock s
        LEFT JOIN main.lot lot ON lot.id=s.lot_id AND lot.archived_at IS NULL
        LEFT JOIN main.storage location ON location.id=s.storage_id AND location.archived_at IS NULL
        LEFT JOIN main.storage lot_storage ON lot_storage.id=lot.storage_id AND lot_storage.archived_at IS NULL
        WHERE s.id IN (SELECT value FROM json_each(?)) AND s.archived_at IS NULL
    """, (json.dumps(list(plan['picks'])),))]
    by_id = {row['id']: row for row in rows}
    lines = collection.decorate(db, [dict(pick, **by_id.get(identifier, {'id': identifier, 'location': 'Stock row unavailable'}))
                                     for identifier, pick in plan['picks'].items()])
    groups = defaultdict(list)
    for line in sorted(lines, key=lambda line: (line['location'].casefold(), (line['name'] or '').casefold(), line['id'])):
        groups[line['location'], line.get('storage_id')].append(line)
    missing = collection.decorate(db, [dict(item_id=item, color_id=colour, quantity=quantity)
                                       for (item, colour), quantity in _remaining(plan).items()])
    return dict(groups=groups, missing=missing, ready=not missing and bool(plan['picks'])
                and all(pick['picked'] == pick['quantity'] for pick in plan['picks'].values()))


def _finish(db, plan):
    if _remaining(plan):
        raise ValueError('Reserve the missing pieces before completing this build.')
    if any(pick['picked'] != pick['quantity'] for pick in plan['picks'].values()):
        raise ValueError('Check off the remaining pieces first.')
    # Release our own quantities inside the same write lock; other reservations stay protected.
    plan['status'] = 'complete'
    _save(db, plan)
    rows = {row['id']: row for row in build_scout.stock_rows(db)}
    for identifier, pick in plan['picks'].items():
        row = rows.get(identifier)
        if row is None or row['have'] < pick['quantity'] or (row['item_id'], row['color_id']) != (pick['item_id'], pick['color_id']):
            raise ValueError('Inventory changed. Refresh the reservation and review the pick list.')
    if plan['item_id'] is not None:
        _, current = official(db, plan['item_id'])
        if sorted((item, colour or 0, qty) for item, colour, qty in current) != sorted(
                (item, colour or 0, qty) for item, colour, qty in plan['needs']):
            raise ValueError('The set inventory changed. Cancel this plan and start a new one.')
        via, actor = origin()
        made = found_copy.make_copy_in(db, plan['item_id'], [(identifier, pick['quantity']) for identifier, pick in plan['picks'].items()],
                                       via=via, actor=actor, operation_key=OPERATION_KEY.get(), note='Built from a saved pick list')
        plan['copy_id'] = made['copy_id']
    else:
        # MOCs keep their recipe and holding record in the plan, outside loose stock.
        for identifier, pick in plan['picks'].items():
            db.execute('UPDATE main.stock SET quantity=quantity-?, updated_at=CURRENT_TIMESTAMP WHERE id=?', (pick['quantity'], identifier))


def change(db, identifier, action, *, stock_id=None, quantity=None):
    with transaction(db):
        plan = load(db, identifier)
        if action == 'take_apart' and plan['status'] == 'complete' and plan['item_id'] is None:
            for item, colour, count in plan['needs']:
                stock.add_loose(db, item_id=item, color_id=colour, quantity=count, condition='used', record=False)
            plan['status'] = 'disassembled'
        elif plan['status'] != 'active':
            return plan
        elif action == 'refresh':
            previous = plan['picks']
            plan['picks'] = {}
            _save(db, plan)
            plan['picks'] = _planned_picks(db, plan['needs'], plan['sources'], previous)
        elif action == 'pick':
            pick = plan['picks'].get(stock_id)
            if pick is None or not isinstance(quantity, int) or not 0 <= quantity <= pick['quantity']:
                raise ValueError('Choose a valid quantity for this pick.')
            pick['picked'] = quantity
        elif action == 'cancel':
            plan['status'] = 'cancelled'
        elif action == 'finish':
            _finish(db, plan)
        else:
            raise ValueError('Unknown build action.')
        _save(db, plan)
    return plan


def shopping(db, identifiers):
    missing = Counter()
    for identifier in dict.fromkeys(identifiers):
        plan = load(db, identifier)
        if plan['status'] == 'active':
            missing.update(_remaining(plan))
    return gaps.export_lines(db, {(item, colour, 'N'): quantity for (item, colour), quantity in missing.items()})


def _copy_lines(db, copy_id):
    copy = db.execute('SELECT * FROM main.copy WHERE id=? AND archived_at IS NULL', (copy_id,)).fetchone()
    if copy is None or copy['completeness'] == 'sealed':
        raise ValueError('Choose an unsealed set copy from your collection.')
    lines, _ = collection._consists(db, copy['item_id'], 'set', dict(copy, entity='copy'))
    made = db.execute("SELECT 1 FROM main.event WHERE entity_kind='copy' AND entity_id=? AND field=?", (copy_id, found_copy.FIELD)).fetchone()
    if not lines or not (copy['completeness'] == 'complete' or made or collection._has_checked_flag(db, copy_id)):
        raise ValueError('Check the parts in this copy or mark it complete before taking it apart.')
    returned = Counter()
    for line in lines:
        present = max(0, line['quantity'] - (line['missing'] or 0))
        if line.get('minifig') and present and (line.get('parts_missing') or line.get('parts_damaged')):
            raise ValueError('Review the incomplete minifigures before taking this copy apart.')
        damaged = min(present, line['damaged'] or 0)
        returned[line['item_id'], line['color_id'], 'damaged'] += damaged
        returned[line['item_id'], line['color_id'], 'used'] += present - damaged
    return dict(copy), +returned


def disassembly_preview(db, copy_id):
    copy, returned = _copy_lines(db, copy_id)
    label = items.labels(db, [(copy['item_id'], None)])[(copy['item_id'], None)]
    return dict(id=copy_id, item_id=copy['item_id'], name=label.name or label.number,
                copy_label=collection.copy_labels(db, [copy_id])[copy_id],
                lines=collection.decorate(db, [dict(item_id=item, color_id=colour, condition=condition, quantity=quantity)
                                               for (item, colour, condition), quantity in returned.items()]))


def disassemble(db, copy_id, storage_id=None):
    with transaction(db):
        if storage_id and not db.execute('SELECT 1 FROM main.storage WHERE id=? AND archived_at IS NULL', (storage_id,)).fetchone():
            raise ValueError('Choose an available storage bin.')
        copy, returned = _copy_lines(db, copy_id)
        for (item, colour, condition), quantity in returned.items():
            stock.add_loose(db, item_id=item, color_id=colour, quantity=quantity, condition=condition,
                            storage_id=storage_id, note='Returned from a disassembled set', record=False)
        from ..store4.connect import now
        stamp = now()
        # Record the archive under a distinct event so ordinary archive Undo cannot duplicate the returned stock.
        from .admin import audit
        db.execute('UPDATE main.copy SET archived_at=?, updated_at=? WHERE id=?', (stamp, stamp, copy_id))
        audit(db, 'copy:' + copy_id, 'disassembled', {'archived_at': None},
              {'archived_at': stamp, 'pieces': sum(returned.values()), 'storage_id': storage_id})
    return copy['item_id']
