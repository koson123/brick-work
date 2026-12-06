"""Build plans reserve real stock and persist their progress through normal entry points."""
from bs4 import BeautifulSoup
import pytest

from brickwork.core import build_projects, build_scout
from tests.app4 import app4, client, coll, csrf, pair, read, world  # noqa: F401


def test_reserve_pick_complete_and_disassemble_copy(client, world, read):
    token = csrf(client)
    route = f'/build-plans/new/{world.gate}'
    preview = client.get(route)
    assert preview.status_code == 200 and b'Reserve available pieces' in preview.data
    started = client.post(route, data={'csrf_token': token})
    assert started.status_code == 302
    location = started.headers['Location']
    identifier = location.rsplit('/', 1)[-1]
    repeated = client.post(route, data={'csrf_token': token})
    assert repeated.headers['Location'] == location

    with read() as db:
        plan = build_projects.load(db, identifier)
        assert plan['picks']
        offered = {row['id']: row['have'] for row in build_scout.stock_rows(db)}
        for stock_id, picked in plan['picks'].items():
            held = db.execute('SELECT quantity FROM main.stock WHERE id=?', (stock_id,)).fetchone()[0]
            assert offered.get(stock_id, 0) <= held - picked['quantity']

    incomplete = client.post(location, data={'csrf_token': token, 'action': 'finish'}, follow_redirects=True)
    assert b'Check off the remaining pieces first' in incomplete.data
    for stock_id, picked in plan['picks'].items():
        saved = client.post(location, data={'csrf_token': token, 'stock_id': stock_id, 'action': 'pick',
                                            'quantity': 0, 'all': picked['quantity']})
        assert saved.status_code == 302
    page = BeautifulSoup(client.get(location).data, 'html.parser')
    assert not page.select_one('button[value=finish]').has_attr('disabled')

    finish = client.post(location, data={'csrf_token': token, 'action': 'finish'})
    assert finish.status_code == 302 and '?copy=' in finish.headers['Location']
    with read() as db:
        made = build_projects.load(db, identifier)
        assert made['status'] == 'complete'
        assert db.execute('SELECT completeness FROM main.copy WHERE id=?', (made['copy_id'],)).fetchone()[0] == 'complete'

    take_apart = '/collection/copy/' + made['copy_id'] + '/take-apart'
    assert b'Pieces to return' in client.get(take_apart).data
    assert client.post(take_apart, data={'csrf_token': token}).status_code == 302
    assert client.post(take_apart, data={'csrf_token': token}).status_code == 302
    with read() as db:
        assert db.execute('SELECT archived_at FROM main.copy WHERE id=?', (made['copy_id'],)).fetchone()[0]
        total = db.execute("SELECT count(*) FROM main.event WHERE field='disassembled' AND entity_id=?", (made['copy_id'],)).fetchone()[0]
        assert total == 1


def test_custom_plans_do_not_double_reserve_and_export_one_list(client, world, read):
    token = csrf(client)
    csv = 'Part,Color,Quantity\n3001,4,6\n'
    paths = []
    for name in ('Custom shed', 'Custom tower'):
        response = client.post('/build-plans', data={'csrf_token': token, 'name': name, 'parts': csv})
        assert response.status_code == 302, response.data
        paths.append(response.headers['Location'])
    first_id, second_id = [path.rsplit('/', 1)[-1] for path in paths]
    with read() as db:
        first, second = [build_projects.load(db, identifier) for identifier in (first_id, second_id)]
        assert first['picks'] and not second['picks']
    xml = client.get('/build-plans/shopping.xml', query_string=[('plan', first_id), ('plan', second_id)])
    assert xml.status_code == 200 and b'<MINQTY>7</MINQTY>' in xml.data
    assert client.post(paths[0], data={'csrf_token': token, 'action': 'cancel'}).status_code == 302
    assert client.post(paths[1], data={'csrf_token': token, 'action': 'refresh'}).status_code == 302
    with read() as db:
        second = build_projects.load(db, second_id)
        assert sum(line['quantity'] for line in second['picks'].values()) == 5


def test_failed_reservation_change_preserves_stock(coll, world, read):
    with read() as db:
        with pytest.raises(ValueError, match='unknown Rebrickable'):
            build_projects.import_parts(db, 'Part,Color,Quantity\nno-such-part,4,1\n')
        assert not build_projects.listing(db)


def test_import_ldraw_resolves_embedded_submodel_counts(tmp_path, monkeypatch):
    from contextlib import closing
    from pathlib import Path
    from shutil import copyfile

    from tests.test_store4_ldraw import attached, colour_ids, item_ids, make

    _, catalogue = make(tmp_path)
    media = tmp_path / 'media'
    library = media / 'data' / 'ldraw'
    (library / 'parts').mkdir(parents=True)
    fixture = Path(__file__).parent / 'fixtures' / 'model3d' / 'ldraw'
    copyfile(fixture / 'LDConfig.ldr', library / 'LDConfig.ldr')
    (library / 'parts' / '3004.dat').write_text('0 A brick\n0 !LDRAW_ORG Part\n3 16 0 0 0 20 0 0 0 0 20\n')
    monkeypatch.setenv('BW_MEDIA_PATH', str(media))
    placement = '0 0 0 1 0 0 0 1 0 0 0 1'
    model = f"""0 FILE Main.ldr
0 Main model
1 4 {placement} unit.ldr
1 4 {placement} unit.ldr
0 FILE unit.ldr
0 One unit
1 16 {placement} 3004.dat
0 NOFILE
""".encode()
    with closing(attached(catalogue)) as db:
        assert build_projects.import_model(db, model, '.mpd') == [(item_ids(catalogue)['3004'], colour_ids(catalogue)['4'], 2)]
        with pytest.raises(ValueError, match='missing LDraw files'):
            build_projects.import_model(db, model.replace(b'3004.dat', b'9999999.dat'), '.mpd')


def test_bin_label_page_opens_a_pick_list_for_that_bin(client, coll, world):
    token = csrf(client)
    red_bin = coll.storage('Pick bin red')
    white_bin = coll.storage('Pick bin white')
    coll.sql("UPDATE stock SET storage_id=? WHERE kind='part' AND color_id=?", (red_bin, world.red))
    coll.sql("UPDATE stock SET storage_id=? WHERE kind='part' AND color_id=?", (white_bin, world.white))
    plan = client.post('/build-plans', data={'csrf_token': token, 'name': 'Two bins',
                                            'parts': 'Part,Color,Quantity\n3001,4,1\n3023,15,1\n'})
    storage = BeautifulSoup(client.get(f'/workbench/storage/{red_bin}').data, 'html.parser')
    link = storage.find('a', string='Build picks in this bin')['href']
    overview = BeautifulSoup(client.get(link).data, 'html.parser')
    href = overview.find('a', string='Two bins')['href']
    assert href.startswith(plan.headers['Location'])
    page = BeautifulSoup(client.get(href).data, 'html.parser')
    assert [h.get_text(strip=True) for h in page.select('.build-project-panel h2')] == ['Pick bin red']
    pick = page.select_one('input[name=stock_id]')['value']
    response = client.post(href, data={'csrf_token': token, 'action': 'pick', 'stock_id': pick, 'quantity': 1})
    assert response.headers['Location'] == href
