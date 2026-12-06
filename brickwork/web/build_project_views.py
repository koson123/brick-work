"""Build plans and checked-copy disassembly in the web app."""
from pathlib import PurePath

from flask import abort, current_app, flash, g, redirect, request, url_for
from flask_login import login_required

from ..core import build_projects, errors
from ..store4.errors import Store4Error
from . import views


def _sources(values):
    # Parts in an intact copy can be compared in Build Scout. The pick list pulls loose stock.
    return dict(lots=list(dict.fromkeys(values.getlist('lot'))), storages=list(dict.fromkeys(values.getlist('storage'))),
                loose=values.get('loose') == '1', damaged=False)


def _display(**context):
    return views.render_no_store('web/toni/web/bw_build_projects.html', csrf_token=views.bw_add_token(),
                                 can_edit=views.bw_collection_editable(), **context)


@views.web_page.route('/build-plans', methods=['GET', 'POST'])
@login_required
def bw_build_projects():
    if request.method == 'POST':
        views._guard()
        try:
            upload = request.files.get('parts_file')
            data = upload.stream.read(400_001) if upload and upload.filename else None
            suffix = PurePath(upload.filename).suffix.lower() if data is not None else ''
            if data is not None and (len(data) > 400_000 or suffix not in ('.csv', '.ldr', '.mpd')):
                raise ValueError('Choose a CSV, LDR, or MPD file no larger than 400 KB.')
            with views._database() as db:
                if suffix in ('.ldr', '.mpd'):
                    imported = build_projects.import_model(db, data, suffix)
                    identifier = build_projects.start(db, title=request.form.get('name'), imported=imported)
                else:
                    source = data.decode('utf-8-sig') if data is not None else request.form.get('parts', '')
                    identifier = build_projects.start(db, title=request.form.get('name'), parts=source)
            return redirect(url_for('web.bw_build_project', identifier=identifier))
        except UnicodeError:
            flash('Choose a UTF-8 Rebrickable CSV file.', 'error')
        except (ValueError, Store4Error, errors.BrickWorkError) as exc:
            flash(str(exc), 'error')
    with views._database(read_only=True, require_catalogue=False) as db:
        bin_id = request.args.get('bin')
        location = _bin(db, bin_id)
        entries = build_projects.at_bin(db, bin_id) if location else build_projects.listing(db)
        return _display(projects=entries, location=location)


def _bin(db, identifier):
    if not identifier:
        return None
    row = db.execute('SELECT id, name FROM main.storage WHERE id=? AND archived_at IS NULL', (identifier,)).fetchone()
    if row is None:
        abort(404, 'Storage bin is unavailable.')
    return dict(row)


@views.web_page.route('/build-plans/new/<int:item_id>', methods=['GET', 'POST'])
@login_required
def bw_build_project_preview(item_id):
    try:
        sources = _sources(request.form if request.method == 'POST' else request.args)
        if request.method == 'POST':
            views._guard()
            with views._database() as db:
                identifier = build_projects.start(db, item_id=item_id, sources=sources)
            return redirect(url_for('web.bw_build_project', identifier=identifier))
        with views._database(read_only=True) as db:
            plan = build_projects.preview(db, item_id, sources)
            return _display(plan=plan, detail=build_projects.view(db, plan))
    except (ValueError, Store4Error, errors.BrickWorkError) as exc:
        flash(str(exc), 'error')
        return redirect(url_for('web.bw_build_scout_set', item_id=item_id))


@views.web_page.route('/build-plans/<identifier>', methods=['GET', 'POST'])
@login_required
def bw_build_project(identifier):
    bin_id = request.args.get('bin')
    if request.method == 'POST':
        views._guard()
        try:
            with views._database() as db:
                action = request.form.get('action')
                quantity = int(request.form.get('all') or request.form['quantity']) if action == 'pick' else None
                plan = build_projects.change(db, identifier, action, stock_id=request.form.get('stock_id'), quantity=quantity)
            if plan.get('copy_id') and plan['status'] == 'complete':
                return redirect(url_for('web.bw_collection_item', item_id=plan['item_id'], copy=plan['copy_id']))
        except (ValueError, KeyError, Store4Error, errors.BrickWorkError) as exc:
            flash(str(exc), 'error')
        return redirect(url_for('web.bw_build_project', identifier=identifier, bin=bin_id))
    try:
        with views._database(read_only=True) as db:
            plan = build_projects.load(db, identifier)
            detail = build_projects.view(db, plan)
            location = _bin(db, bin_id)
            if location:
                detail['groups'] = {key: lines for key, lines in detail['groups'].items() if key[1] == bin_id}
            return _display(plan=plan, detail=detail, location=location)
    except ValueError as exc:
        abort(404, str(exc))


@views.web_page.get('/build-plans/shopping.xml')
@login_required
def bw_build_shopping():
    try:
        with views._database(read_only=True) as db:
            data = build_projects.shopping(db, request.args.getlist('plan'))
    except ValueError as exc:
        abort(404, str(exc))
    if not data['lines']:
        flash('The selected plans have no BrickLink-mapped missing pieces to export.', 'error')
        return redirect(url_for('web.bw_build_projects'))
    response = current_app.response_class(data['xml'], mimetype='application/xml')
    response.headers['Content-Disposition'] = 'attachment; filename="build-shopping-list.xml"'
    response.headers['X-Brick-Work-Skipped-Lines'] = str(len(data['skipped']))
    return views.no_store(response)


@views.web_page.route('/collection/copy/<copy_id>/take-apart', methods=['GET', 'POST'])
@login_required
def bw_take_apart(copy_id):
    try:
        if request.method == 'POST':
            views._guard()
            with views._database() as db:
                build_projects.disassemble(db, copy_id, request.form.get('storage_id') or None)
            flash('Pieces returned to loose inventory.', 'success')
            return redirect(url_for('web.bw_sets'))
        with views._database(read_only=True) as db:
            preview = build_projects.disassembly_preview(db, copy_id)
            storages = build_projects.collection.options(db)['storages']
        g.bw_nav_type = 'S'
        return views.render_no_store('web/toni/web/bw_take_apart.html', preview=preview, storages=storages,
                                     can_edit=views.bw_collection_editable(), csrf_token=views.bw_add_token())
    except (ValueError, Store4Error, errors.BrickWorkError) as exc:
        flash(str(exc), 'error')
        return redirect(url_for('web.bw_sets'))


@views.web_page.get('/tools')
@login_required
def bw_workflow_tools():
    return views.render_no_store('web/toni/web/bw_workflow_tools.html')
