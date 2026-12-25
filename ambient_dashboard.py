"""
ambient_dashboard.py
====================
Flask Blueprint for the ambient library page (/ambient): import a local audio file, cut and
fade a selection, and manage the saved tracks.

Endpoints:
    GET  /ambient                          — the page
    POST /api/ambient/upload               — multipart 'file'; returns duration + waveform peaks
    GET  /api/ambient/upload/<id>/audio    — the uploaded file, for the selection preview
    POST /api/ambient/upload/<id>/save     — cut, fade, level and add to the library (JSON)
    GET  /api/ambient/<slug>/audio         — a library track
    POST /api/ambient/<slug>/edit          — edit licence details (JSON)
    POST /api/ambient/<slug>/delete        — delete a track

Input:  Browser requests
Output: HTML page, JSON responses, audio
Logs:   logs/ambient_dashboard.log
"""

# 1. Third-party libraries
from flask import Blueprint, abort, jsonify, render_template, request, send_file

# 2. Local modules
from modules import ambient_engine
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('ambient_dashboard')

ambient_bp = Blueprint('ambient', __name__)

CONFIG_CHANNEL = 'horror'   # the channel whose config holds the 'ambient' section
_MIME = {'.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg', '.flac': 'audio/flac'}


def _config() -> dict:
    """Return the merged config that holds the ambient settings."""
    return load_channel_config(CONFIG_CHANNEL)


@ambient_bp.route('/ambient')
def ambient_page():
    """Render the ambient library page."""
    config = _config()
    return render_template('ambient.html', active='ambient', ac=config['ambient'],
                           **ambient_engine.list_clips(config))


@ambient_bp.route('/api/ambient/upload', methods=['POST'])
def api_ambient_upload():
    """Store an uploaded audio file and return its duration and waveform."""
    config = _config()
    limit = config['ambient']['max_upload_mb']
    if (request.content_length or 0) > limit * 1024 * 1024:
        return jsonify({'success': False, 'error': f'The file is larger than {limit} MB'}), 413
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'success': False, 'error': 'Choose an audio file'}), 400
    res = ambient_engine.save_upload(file.stream, file.filename, config)
    return jsonify(res), (200 if res['success'] else 400)


@ambient_bp.route('/api/ambient/upload/<upload_id>/audio')
def api_ambient_upload_audio(upload_id: str):
    """Serve an uploaded file for the selection preview."""
    upload = ambient_engine.load_upload(upload_id, _config())
    if not upload:
        abort(404)
    return send_file(upload['path'].resolve(), conditional=True, mimetype=_MIME.get(upload['path'].suffix))


@ambient_bp.route('/api/ambient/upload/<upload_id>/save', methods=['POST'])
def api_ambient_save(upload_id: str):
    """Cut, fade and level the selection, then add it to the library."""
    res = ambient_engine.save_clip(upload_id, request.get_json(silent=True) or {}, _config())
    if res['success']:
        return jsonify({'success': True, 'slug': res['slug']})
    return jsonify(res), 400


@ambient_bp.route('/api/ambient/<slug>/audio')
def api_ambient_audio(slug: str):
    """Serve a library track."""
    config = _config()
    if not ambient_engine.load_clip(slug, config):
        abort(404)
    return send_file(ambient_engine.clip_paths(slug, config)['wav'].resolve(), conditional=True, mimetype='audio/wav')


@ambient_bp.route('/api/ambient/<slug>/edit', methods=['POST'])
def api_ambient_edit(slug: str):
    """Edit a track's licence details."""
    res = ambient_engine.update_clip(slug, request.get_json(silent=True) or {}, _config())
    return jsonify(res), (200 if res['success'] else 400)


@ambient_bp.route('/api/ambient/<slug>/delete', methods=['POST'])
def api_ambient_delete(slug: str):
    """Delete a track from the library."""
    res = ambient_engine.delete_clip(slug, _config())
    return jsonify(res), (200 if res['success'] else 400)
