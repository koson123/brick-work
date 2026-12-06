"""Regressions for the catalog artwork fallback and the local 3D model route."""
from pathlib import Path
from shutil import copyfile, copytree

from bs4 import BeautifulSoup

from brickwork.core import pictures
from tests.app4 import app4, client, coll, pair, read, world  # noqa: F401 (fixtures)
from tests.sources4 import add_picture_url


def test_catalogue_image_uses_exact_part_color(pair, world, read):
    url = 'https://cdn.rebrickable.com/media/parts/red-brick.png'
    add_picture_url(pair, world.brick, world.red, url)
    add_picture_url(pair, world.brick, world.white, 'https://other.invalid/white-brick.png')
    with read() as db:
        images = pictures.catalogue_urls(db, {(world.brick, world.red), (world.brick, world.white)})
    assert images == {(world.brick, world.red): url}


def test_set_viewer_loads_authored_steps(client, world, tmp_path, monkeypatch):
    monkeypatch.setenv('BW_MEDIA_PATH', str(tmp_path))
    url = f'/collection/item/{world.keep}/model'
    page = BeautifulSoup(client.get(f'/collection/item/{world.keep}').data, 'html.parser')
    assert page.select_one('[data-set-model]')['data-set-model'] == url
    assert client.get(url).status_code == 404
    assert client.get(f'/collection/item/{world.brick}/model').status_code == 404

    fixture = Path(__file__).parent / 'fixtures' / 'model3d'
    models = tmp_path / 'data' / 'models'
    models.mkdir(parents=True)
    copytree(fixture / 'ldraw', tmp_path / 'data' / 'ldraw')
    copyfile(fixture / 'fixture.mpd', models / '1000-1.mpd')

    response = client.get(url)
    assert response.status_code == 200, response.data
    assert response.cache_control.no_store
    steps = response.json['steps']
    assert [sum(part['count'] for part in step['parts']) for step in steps] == [3, 1, 2, 2]
    assert all(group['vertices'] for step in steps for group in step['groups'])


def test_build_search_compares_selected_sets_without_moving_stock(client, coll, world, read):
    from brickwork.core import build_scout

    coll.sql("UPDATE stock SET archived_at='2026-11-01T00:00:00Z'")
    coll.sql('UPDATE copy_part SET checked=1 WHERE copy_id=?', (world.copy_a,))
    with read() as db:
        assert not build_scout.comparison_pile(db)
        selected = build_scout.comparison_pile(db, copies=[world.copy_a])
        assert selected and build_scout.comparison_pile(db, copies=[world.copy_a, world.copy_a]) == selected
    url = f'/workbench/build-scout/{world.keep}?copy={world.copy_a}'
    page = BeautifulSoup(client.get(url).data, 'html.parser')
    assert 'includes parts from your selected sets' in page.get_text()
    assert page.select_one('[data-bs-build]') is None
    with read() as db:
        assert not build_scout.comparison_pile(db)
