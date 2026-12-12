import logging
import os
import re
import requests
import sys
import tempfile
import time
from urllib.parse import quote
from datetime import datetime, date
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, Request, session, send_from_directory, \
	make_response, g, url_for, stream_with_context, Response
from requests.exceptions import HTTPError
from werkzeug.utils import secure_filename
from werkzeug.exceptions import BadGateway, RequestEntityTooLarge

from ocr_service import run_google_ocr, run_sarvam_ocr, stream_sarvam_ocr

if os.environ.get('SKRUTABLE_DEBUG_TIMING'):
	import skrutable.utils as _skrutable_utils
	_skrutable_utils._DEBUG_TIMING = True

from skrutable import __version__ as BACK_END_VERSION
from skrutable.transliteration import Transliterator
from skrutable.scansion import Scanner
from skrutable.meter_identification import MeterIdentifier
from skrutable.meter_patterns import meter_melodies
from skrutable.splitting import Splitter
from skrutable.scheme_detection import SchemeDetector

# overcome issue with Werkzeug 3.1 where max_form_memory_size default 500 KB causes 413 Request Entity Too Large

MAX_CONTENT_LENGTH_MB = 128
MB_SIZE = 1024 * 1024

class CustomRequest(Request):
    max_form_memory_size = MAX_CONTENT_LENGTH_MB * MB_SIZE

class CustomFlask(Flask):
    request_class = CustomRequest

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

# quiet the sarvamai SDK's HTTP client, which logs every request at INFO
# (including ~2s job-status polls)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

app = CustomFlask(__name__)
app.config["DEBUG"] = True
app.config["SECRET_KEY"] = "asdlkvumnxlapoiqyernxnfjtuzimzjdhryien" # for session, no actual need for secrecy
app.config['MAX_CONTENT_LENGTH'] = MAX_CONTENT_LENGTH_MB * MB_SIZE

def run_identify_meter_batch(verses, r_o, r_k_m, from_scheme):
	"""Run identify_meter on a list of verse strings, respecting NO_PARALLEL and DEBUG_TIMING flags.
	Returns (verse_objects, duration_secs)."""
	if os.environ.get('SKRUTABLE_DEBUG_TIMING'):
		from skrutable.meter_identification import _category_totals
		from skrutable.utils import _section_totals
		_section_totals.clear()
		_category_totals.clear()

	starting_time = datetime.now().time()

	if os.environ.get('SKRUTABLE_NO_PARALLEL'):
		try:
			from tqdm import tqdm as _tqdm
			verse_iter = _tqdm(verses, desc='identifying', unit='verse', file=sys.stderr)
		except ImportError:
			verse_iter = verses
		verse_objects = [MI.identify_meter(s, resplit_option=r_o, resplit_keep_midpoint=r_k_m, from_scheme=from_scheme) for s in verse_iter]
	else:
		verse_objects = MI.identify_meter_batch(
			verses,
			resplit_option=r_o,
			resplit_keep_midpoint=r_k_m,
			from_scheme=from_scheme,
		)

	ending_time = datetime.now().time()
	delta = datetime.combine(date.today(), ending_time) - datetime.combine(date.today(), starting_time)
	duration_secs = delta.seconds + delta.microseconds / 1000000

	if os.environ.get('SKRUTABLE_DEBUG_TIMING'):
		from skrutable.meter_identification import flush_profiling_report, BATCH_MAX_WORKERS
		flush_profiling_report(
			wall_clock_secs=duration_secs,
			parallel_workers=None if os.environ.get('SKRUTABLE_NO_PARALLEL') else BATCH_MAX_WORKERS,
		)

	return verse_objects, duration_secs


# for serving static files from assets folder
@app.route('/assets/<path:name>')
def serve_files(name):
	if name.endswith('.json'):
		abort(404)
	return send_from_directory('assets', name)

# Skrutable main objects
T = Transliterator()
S = Scanner()
MI = MeterIdentifier()
Spl = Splitter()
SD = SchemeDetector()

# --- Pure helper functions (no session, no g, no Flask) ---

def do_transliterate(input_text, from_scheme, to_scheme, avoid_virama_indic_scripts=True, avoid_virama_non_indic_scripts=False, preserve_anunasika=True, preserve_dandas=False):
	return T.transliterate(
		input_text,
		from_scheme=from_scheme,
		to_scheme=to_scheme,
		avoid_virama_indic_scripts=avoid_virama_indic_scripts,
		avoid_virama_non_indic_scripts=avoid_virama_non_indic_scripts,
		preserve_anunasika=preserve_anunasika,
		preserve_dandas=preserve_dandas,
	)

def do_scan(input_text, from_scheme, show_weights, show_morae, show_gaRas, show_alignment):
	V = S.scan(input_text, from_scheme=from_scheme)
	summary = V.summarize(
		show_weights=show_weights,
		show_morae=show_morae,
		show_gaRas=show_gaRas,
		show_alignment=show_alignment,
		show_label=False,
	)
	return summary, V

def do_identify_meter(input_text, from_scheme, resplit_option, show_weights, show_morae, show_gaRas, show_alignment):
	"""Returns (summary_text, meter_label_hk, melody_options_list)."""
	r_o, r_k_m = parse_complex_resplit_option(resplit_option)
	V = MI.identify_meter(
		input_text,
		resplit_option=r_o,
		resplit_keep_midpoint=r_k_m,
		from_scheme=from_scheme,
	)
	summary = V.summarize(
		show_weights=show_weights,
		show_morae=show_morae,
		show_gaRas=show_gaRas,
		show_alignment=show_alignment,
		show_label=True,
	)
	short_meter_label = V.meter_label[:V.meter_label.find(' ')]
	if short_meter_label in meter_melodies:
		meter_label_hk = T.transliterate(short_meter_label, from_scheme='IAST', to_scheme='HK')
		melody_options_list = meter_melodies[short_meter_label]
	else:
		meter_label_hk = ""
		melody_options_list = []
	return summary, meter_label_hk, melody_options_list, V

def do_split(input_text, from_scheme, to_scheme, splitter_model="dharmamitra_2024_sept",
			 preserve_compound_hyphens=True, preserve_punctuation=True, avoid_virama_indic_scripts=True,
			 avoid_virama_non_indic_scripts=False, preserve_dandas=False):
	# keep original dandas through the splitter (which treats them as punctuation);
	# the final transliteration then applies the user's preserve_dandas choice
	IAST_input = T.transliterate(input_text, from_scheme=from_scheme, to_scheme='IAST', preserve_dandas=True)
	split_result = Spl.split(
		IAST_input,
		splitter_model=splitter_model,
		preserve_compound_hyphens=preserve_compound_hyphens,
		preserve_punctuation=preserve_punctuation,
	)
	result = T.transliterate(
		split_result,
		from_scheme='IAST',
		to_scheme=to_scheme,
		avoid_virama_indic_scripts=avoid_virama_indic_scripts,
		avoid_virama_non_indic_scripts=avoid_virama_non_indic_scripts,
		preserve_dandas=preserve_dandas,
	)
	# TODO: Remove once 2018 splitter server restored
	if split_result.startswith("The server for the 2018 model is temporarily down"):
		result = split_result
	return result

def serialize_diagnostic(diag):
	"""Serialize a Verse.diagnostic value to a JSON-safe dict."""
	if diag is None:
		return None
	from skrutable.meter_identification import Diagnostic
	def _serialize_one(d):
		return {
			"perfect_id_label": d.perfect_id_label,
			"imperfect_label_sanskrit": d.imperfect_label_sanskrit,  # dict w/ int or str keys, or None
			"imperfect_label_english": d.imperfect_label_english,    # dict w/ int or str keys, or None
			"problem_syllables": d.problem_syllables,                # dict w/ int or str keys, or None
			"notable_syllables": d.notable_syllables,                # dict w/ int or str keys, or None
			"notable_label_sanskrit": d.notable_label_sanskrit,      # dict w/ int or str keys, or None
			"notable_label_english": d.notable_label_english,        # dict w/ int or str keys, or None
			"canonical_gana": getattr(d, 'canonical_gana', None),   # dict w/ int keys, or None
		}
	# Bare Diagnostic (samavṛtta, upajāti, jāti): fields are dicts keyed by pada int (1–4)
	if isinstance(diag, Diagnostic):
		return {"type": "pada", **_serialize_one(diag)}
	# Dict of Diagnostics (anuṣṭubh): keys 'ab'/'cd', each Diagnostic keyed by 'odd'/'even'
	if isinstance(diag, dict):
		result = {"type": "half"}
		for half_key, d in diag.items():
			result[half_key] = _serialize_one(d)
		return result
	return None

def serialize_alternatives(V):
	"""Serialize V.alternatives to a JSON-safe list, or [] if none."""
	alts = getattr(V, 'alternatives', [])
	if not alts:
		return []
	return [
		{"meter_label": a["meter_label"], "diagnostic": serialize_diagnostic(a["diagnostic"])}
		for a in alts
	]

def resolve_from_scheme(input_text, from_scheme):
	"""If from_scheme is 'Auto', detect it. Returns (resolved, detected, confidence)."""
	if from_scheme != "Auto":
		return from_scheme, None, None
	try:
		detected = SD.detect_scheme(input_text)
		if detected is None:
			return "IAST", None, None
		return detected, detected, SD.confidence
	except Exception:
		return "IAST", "IAST", "low"

# variable names for flask.session() object
SELECT_ELEMENT_NAMES = [
	"skrutable_action",
	"from_scheme", "to_scheme",
	"resplit_option",
	]
CHECKBOX_ELEMENT_NAMES = [
	"weights", "morae", "gaRas",
	"alignment",
	]
melody_variable_names = [
	"meter_label", "melody_options"
	]
extra_option_names = [
	"avoid_virama_indic_scripts",
	"avoid_virama_non_indic_scripts",
	"preserve_anunasika",
	"preserve_dandas",
	# "include_single_pada",  # TODO: enable later
	"preserve_compound_hyphens",
	"preserve_punctuation",
	"splitter_model",
	"batch_correction_mode",
	"workbench_meter_html_output",
	"explanation_language",
	"input_mode",
]
SESSION_VARIABLE_NAMES = (
	SELECT_ELEMENT_NAMES +
	CHECKBOX_ELEMENT_NAMES +
	melody_variable_names +
	extra_option_names +
	["settings_version"]
	)

# Settings migrations: one-time forced changes to settings stored in existing sessions.
# Changing a default in _init_session_defaults() only affects new sessions,
# because existing sessions already hold the old value.
# To also switch existing users over, add an entry here with the next version number.
# Each entry is applied once per session (tracked in session["settings_version"]),
# in order, so users remain free to change the setting back afterwards.
SETTINGS_MIGRATIONS = [
	# (version, {session_key: forced_value})
	(1, {"preserve_anunasika": 1}),  # app v1.17.7: preserve anunāsika by default
	(2, {"batch_correction_mode": 1}),  # app v1.17.7: batch correction mode on by default
	(3, {"explanation_language": "english"}),  # app v1.17.7: explanations default to English
]
LATEST_SETTINGS_VERSION = max([version for version, _ in SETTINGS_MIGRATIONS], default=0)

def find_front_end_version():
	base_dir = os.path.dirname(os.path.abspath(__file__))
	version_file_path = os.path.join(base_dir, 'VERSION')
	with open(version_file_path, 'r', encoding='utf8') as file:
		# Assuming the __version__ line is the first line
		return file.readline().strip().split('=')[1].strip().replace("'", "").replace('"', '')

FRONT_END_VERSION = find_front_end_version()

# for updating session variables and input
def process_form(form):

	# get text input
	g.text_input = form.get('text_input', '')

	# first do values of "select" elements (i.e. dropdowns)
	for var_name in SELECT_ELEMENT_NAMES:
		# print(var_name, request.form[var_name])
		session[var_name] = form[var_name]

	# then do values of "checkbox" elements for scansion detail
	scan_detail_option_choices = request.form.getlist("scan_detail")
	for var_name in CHECKBOX_ELEMENT_NAMES:
		if var_name in scan_detail_option_choices:
			session[var_name] = 1
		else:
			session[var_name] = 0

	# extra options passed as hidden inputs from JS/localStorage
	for var_name in extra_option_names:
		if var_name in form:
			val = form[var_name]
			if val in ("true", "True", "1"):
				session[var_name] = 1
			elif val in ("false", "False", "0"):
				session[var_name] = 0
			else:
				session[var_name] = val

	session.modified = True

# for meter-id resplit option, which has two parts
def parse_complex_resplit_option(complex_resplit_option):
	if complex_resplit_option.endswith('_keep_mid'):
		resplit_keep_midpoint = True
		resplit_option = complex_resplit_option[:-len('_keep_mid')]
	else:
		resplit_keep_midpoint = False
		resplit_option = complex_resplit_option
	return resplit_option, resplit_keep_midpoint

def _init_session_defaults():
	"""Set all session keys to their defaults (used by upload_file flow)."""
	defaults = {
		"skrutable_action": "",
		"from_scheme": "Auto", "to_scheme": "IAST",
		"weights": 1, "morae": 1, "gaRas": 1, "alignment": 1,
		"resplit_option": "resplit_lite_keep_mid",
		"meter_label": "", "melody_options": [],
		"avoid_virama_indic_scripts": 1,
		"avoid_virama_non_indic_scripts": 0,
		"preserve_anunasika": 1,
		"preserve_dandas": 0,
		"preserve_compound_hyphens": 1,
		"preserve_punctuation": 1,
		"splitter_model": "dharmamitra_2024_sept",
		"batch_correction_mode": 1,
		"workbench_meter_html_output": 1,
		"explanation_language": "english",
		"input_mode": "text",
	}
	for k, v in defaults.items():
		session.setdefault(k, v)
	session.modified = True

def _apply_settings_migrations():
	"""Apply, once each and in order, any settings migrations this session has not yet seen."""
	stored_version = session.get("settings_version", 0)
	if stored_version >= LATEST_SETTINGS_VERSION:
		return
	for version, forced_values in sorted(SETTINGS_MIGRATIONS):
		if version > stored_version:
			session.update(forced_values)
	session["settings_version"] = LATEST_SETTINGS_VERSION
	session.modified = True

def ensure_keys():
	# brand-new session: defaults are already current, so there is nothing to migrate
	if not any(var_name in session for var_name in SESSION_VARIABLE_NAMES):
		session["settings_version"] = LATEST_SETTINGS_VERSION
	# just in case, make sure all keys in session
	for var_name in SESSION_VARIABLE_NAMES:
		if var_name not in session:
			_init_session_defaults()
			break
	# existing session from before a default changed: switch it over, once
	_apply_settings_migrations()

@app.errorhandler(413)
def request_entity_too_large(error):
	if request.path.startswith('/api/') and \
			request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
		return jsonify({"error": str(error)}), 413
	return render_template('errors/413.html', max_size=MAX_CONTENT_LENGTH_MB), 413

@app.errorhandler(415)
def unsupported_media_type(error):
	if request.path.startswith('/api/'):
		return jsonify({"error": "Received neither form nor json input."}), 415
	return str(error), 415

@app.errorhandler(500)
def internal_server_error(error):
	context = {
		'path': request.path,
		'method': request.method,
	}

	if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
		return jsonify({"error": "Internal server error"}), 500
	return render_template('errors/500.html', **context), 500

@app.errorhandler(502)
def bad_gateway_error(error):
	context = {
		'path': request.path,
		'method': request.method,
	}

	if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
		return jsonify({"error": "Bad gateway"}), 502
	return render_template('errors/502.html', **context), 502

MAIN_DEFAULTS = {
	"skrutable_action": "",
	"from_scheme": "Auto",
	"to_scheme": "IAST",
	"weights": 1,
	"morae": 1,
	"gaRas": 1,
	"alignment": 1,
	"resplit_option": "resplit_lite_keep_mid",
	"meter_label": "",
	"melody_options": [],
}

@app.route("/", methods=["GET"])
def index():

	ensure_keys()

	# Build template vars from session, falling back to MAIN_DEFAULTS
	session_kwargs = {k: session.get(k, MAIN_DEFAULTS.get(k)) for k in MAIN_DEFAULTS}
	# Also include extra settings from session
	for k in extra_option_names:
		if k in session:
			session_kwargs[k] = session[k]

	session["input_mode"] = "text"
	session.modified = True
	session_kwargs["input_mode"] = "text"

	example_num = request.args.get("example")
	if example_num and example_num in EXAMPLES:
		ex = EXAMPLES[example_num]
		return render_template(
			'main.html',
			text_input=ex["text_input"],
			text_output=ex["text_output"],
			**{**session_kwargs, **{k: ex[k] for k in ex if k in MAIN_DEFAULTS}, "input_mode": "text"},
		)
	return render_template(
		'main.html',
		text_input="",
		text_output="",
		**session_kwargs,
	)


@app.route("/upload_file", methods=["POST"])
def upload_file():

	ensure_keys()

	# POST with file: process and return download
	if request.files:

		# sync sidebar settings into session
		if request.form:
			process_form(request.form)

		# take in and read file
		input_file = request.files["input_file"]
		input_fn = input_file.filename
		input_data = input_file.stream.read().decode('utf-8')
		g.text_input = input_data

		# carry out chosen action

		resolved_from_scheme, _, _ = resolve_from_scheme(input_data, session["from_scheme"])

		if session["skrutable_action"] == "transliterate":

			output_data = do_transliterate(
				input_data,
				from_scheme=resolved_from_scheme,
				to_scheme=session["to_scheme"],
				avoid_virama_indic_scripts=session["avoid_virama_indic_scripts"],
				avoid_virama_non_indic_scripts=session["avoid_virama_non_indic_scripts"],
				preserve_anunasika=session["preserve_anunasika"],
				preserve_dandas=session["preserve_dandas"],
			)
			output_fn_suffix = '_transliterated'

		elif session["skrutable_action"] == "identify meter":

			verses = input_data.splitlines() # during post \n >> \r\n
			r_o, r_k_m = parse_complex_resplit_option(session["resplit_option"])
			verse_objects, duration_secs = run_identify_meter_batch(verses, r_o, r_k_m, resolved_from_scheme)

			if session.get("batch_correction_mode"):

				verse_data = []
				for V in verse_objects:
					summary = V.summarize(
						show_weights=session["weights"],
						show_morae=session["morae"],
						show_gaRas=session["gaRas"],
						show_alignment=session["alignment"],
						show_label=True,
					)
					verse_data.append({
						"text_raw": V.text_raw,
						"text_syllabified": V.text_syllabified,
						"syllable_weights": V.syllable_weights,
						"morae_per_line": V.morae_per_line,
						"gaRa_abbreviations": V.gaRa_abbreviations,
						"mAtragaNa_abbreviations": V.mAtragaNa_abbreviations,
						"meter_label": V.meter_label,
						"identification_score": V.identification_score,
						"diagnostic": serialize_diagnostic(V.diagnostic),
						"alternatives": serialize_alternatives(V),
						"summary": summary,
					})

				import json as _json
				return render_template(
					"batch_meter_results.html",
					batch_data_json=_json.dumps({
						"verses": verse_data,
						"settings": {
							"resplit_option": session["resplit_option"],
							"from_scheme": resolved_from_scheme,
							"to_scheme": session.get("to_scheme", "IAST"),
							"weights": session["weights"],
							"morae": session["morae"],
							"gaRas": session["gaRas"],
							"alignment": session["alignment"],
							"explanation_language": session.get("explanation_language", "english"),
						},
						"duration_secs": duration_secs,
					}),
				)

			else:

				output_data = ''
				for V in verse_objects:
					summary = V.summarize(
						show_weights=session["weights"],
						show_morae=session["morae"],
						show_gaRas=session["gaRas"],
						show_alignment=session["alignment"],
						show_label=True,
					)
					output_data += V.text_raw + '\n\n' + summary + '\n'

			output_data += "samāptam: %d padyāni, %f kṣaṇāḥ" % ( len(verses), duration_secs )

			output_fn_suffix = '_meter_identified'

		elif session["skrutable_action"] == "split":

			try:
				output_data = do_split(
					input_data,
					from_scheme=resolved_from_scheme,
					to_scheme=session["to_scheme"],
					splitter_model=session["splitter_model"],
					preserve_compound_hyphens=session["preserve_compound_hyphens"],
					preserve_punctuation=session["preserve_punctuation"],
					avoid_virama_indic_scripts=session["avoid_virama_indic_scripts"],
					avoid_virama_non_indic_scripts=session["avoid_virama_non_indic_scripts"],
					preserve_dandas=session["preserve_dandas"],
				)
			except HTTPError as e:
				status = e.response.status_code if e.response is not None else 502
				if status == 413:
					raise BadGateway("Upstream service returned 413 Request Entity Too Large")
					# TODO: have Skrutable backend handle batching to relieve burden on upstream server
				else:
					raise BadGateway(f"Upstream splitting service returned {status}. "
						"The service may be temporarily unavailable.")

			output_fn_suffix = '_split'

		# prepare and return output file

		stem, _, ext = input_fn.rpartition('.')
		if not stem:
			stem, ext = ext, 'txt'
		output_fn = f"{stem}{output_fn_suffix}.{ext}"

		# ASCII fallback for Content-Disposition, plus RFC 5987 filename* for UTF-8
		ascii_fn = secure_filename(output_fn) or f"skrutable_result{output_fn_suffix}.{ext}"
		utf8_fn = quote(output_fn)

		response = make_response(output_data)
		response.headers["Content-Disposition"] = (
			f"attachment; filename=\"{ascii_fn}\"; filename*=UTF-8''{utf8_fn}"
		)
		return response

	# POST with text from textarea: batch identify-meter; output modality depends on batch_correction_mode
	elif request.form.get("input_text"):

		process_form(request.form)

		import json as _json

		input_text = request.form["input_text"]
		verses = input_text.splitlines()

		resolved_from_scheme, _, _ = resolve_from_scheme(input_text, session["from_scheme"])

		r_o, r_k_m = parse_complex_resplit_option(session["resplit_option"])
		verse_objects, duration_secs = run_identify_meter_batch(verses, r_o, r_k_m, resolved_from_scheme)

		if not session.get("batch_correction_mode"):
			output_data = ''
			for V in verse_objects:
				summary = V.summarize(
					show_weights=session["weights"],
					show_morae=session["morae"],
					show_gaRas=session["gaRas"],
					show_alignment=session["alignment"],
					show_label=True,
				)
				output_data += V.text_raw + '\n\n' + summary + '\n'
			output_data += "samāptam: %d padyāni" % len(verses)
			response = make_response(output_data)
			response.headers["Content-Disposition"] = 'attachment; filename="skrutable_meter_identified.txt"'
			return response

		verse_data = []
		for V in verse_objects:
			summary = V.summarize(
				show_weights=session["weights"],
				show_morae=session["morae"],
				show_gaRas=session["gaRas"],
				show_alignment=session["alignment"],
				show_label=True,
			)
			verse_data.append({
				"text_raw": V.text_raw,
				"text_syllabified": V.text_syllabified,
				"syllable_weights": V.syllable_weights,
				"morae_per_line": V.morae_per_line,
				"gaRa_abbreviations": V.gaRa_abbreviations,
				"mAtragaNa_abbreviations": V.mAtragaNa_abbreviations,
				"meter_label": V.meter_label,
				"identification_score": V.identification_score,
				"diagnostic": serialize_diagnostic(V.diagnostic),
				"alternatives": serialize_alternatives(V),
				"summary": summary,
			})

		return render_template(
			"batch_meter_results.html",
			batch_data_json=_json.dumps({
				"verses": verse_data,
				"settings": {
					"resplit_option": session["resplit_option"],
					"from_scheme": resolved_from_scheme,
					"to_scheme": session.get("to_scheme", "IAST"),
					"weights": session["weights"],
					"morae": session["morae"],
					"gaRas": session["gaRas"],
					"alignment": session["alignment"],
					"explanation_language": session.get("explanation_language", "english"),
				},
				"duration_secs": duration_secs,
			}),
		)

@app.route("/batch-meter-correction", methods=["GET"])
def batch_meter_correction():
	return redirect("/?expired=batch")

def _log_ocr_request_stats():
	"""Log detailed job stats (client IP, geo, file info) to learn about usage; returns start time."""
	ip = request.headers.get('X-Forwarded-For', request.remote_addr)
	logger.info("Client IP: %s", ip)
	try:
		geo = requests.get(f"http://ip-api.com/json/{ip}?fields=country,regionName,city,query").json()
		logger.info("Geo info %s:", geo)
	except Exception as e:
		logger.error("Geo lookup failed: %s", e)
	start_time = time.time()
	logger.info("Received OCR request at %s", start_time)
	logger.info("Request method: %s", request.method)
	logger.info("Request content-type: %s", request.content_type)
	logger.info("Request content length: %s", request.content_length)
	if 'pdf_file' in request.files:
		f = request.files.get("pdf_file")
		logger.info("Filename: %s", f.filename)
		logger.info("MIME: %s", f.mimetype)
		logger.info("Size (bytes): %s", len(f.read()))
		f.seek(0)
	else:
		logger.error("No file in request.files")
	return start_time

def _page_numbering_from_form():
	"""(start, step) for the "=== N ===" page labels; step must be at least 1."""
	try:
		start = int(request.form.get("page_number_start", 1))
	except ValueError:
		start = 1
	try:
		step = max(int(request.form.get("page_number_step", 1)), 1)
	except ValueError:
		step = 1
	return start, step

@app.route("/ocr", methods=["GET", "POST"])
def ocr():
	if request.method == "GET":
		return render_template("ocr.html", max_size=MAX_CONTENT_LENGTH_MB)

	start_time = _log_ocr_request_stats()

	# ---------- POST ----------
	provider  = request.form.get("ocr_provider", "google")
	api_key   = request.form.get("api_key", "").strip()
	pdf_file  = request.files.get("pdf_file")

	include_page_numbers    = request.form.get("include_page_numbers") == "yes"
	filter_headers_footers  = request.form.get("filter_headers_footers") == "yes"
	page_number_start, page_number_step = _page_numbering_from_form()

	if not api_key or not pdf_file:
		return "PDF and API key are required.", 400

	with tempfile.TemporaryDirectory() as td:
		pdf_path = Path(td) / secure_filename(pdf_file.filename)
		pdf_file.save(pdf_path)

		try:
			if provider == "sarvam":
				ocr_text, page_count = run_sarvam_ocr(pdf_path, api_key, include_page_numbers, filter_headers_footers,
					page_number_start=page_number_start, page_number_step=page_number_step)
			else:
				ocr_text, page_count = run_google_ocr(pdf_path, api_key, include_page_numbers,
					page_number_start=page_number_start, page_number_step=page_number_step)
		except RuntimeError as exc:
			logger.error("OCR failed: %s", exc)
			if str(exc) == "QUOTA_EXHAUSTED":
				return "Your Sarvam API key has no credits remaining. Add credits at dashboard.sarvam.ai.", 402
			return f"OCR failed: {exc}", 500
		except Exception as exc:
			import traceback
			trace = traceback.format_exc()
			logger.error("OCR failed: %s", exc)
			logger.error("trace: %s", trace)
			return f"OCR failed: {exc}\n\n{trace}", 500

	logger.info("Pages processed: %d", page_count)

	inr_to_usd = None
	if provider == "sarvam":
		try:
			fx = requests.get("https://api.frankfurter.dev/v1/latest?from=INR&to=USD", timeout=5).json()
			inr_to_usd = fx["rates"]["USD"]
		except Exception as e:
			logger.warning("FX lookup failed: %s", e)

	response = make_response(ocr_text)
	response.headers["Content-Type"] = "text/plain; charset=utf-8"
	response.headers["X-Pages-Processed"] = str(page_count)
	if inr_to_usd is not None:
		response.headers["X-INR-To-USD"] = str(inr_to_usd)

	if request.form.get("display_inline") != "yes":
		pdf_stem = Path(secure_filename(pdf_file.filename)).stem
		provider_tag = "sarvam-vision" if provider == "sarvam" else "cloud-vision"
		dl_filename = f"{pdf_stem}-skrutable-{provider_tag}-ocr.txt"
		response.headers["Content-Disposition"] = f"attachment; filename={dl_filename}"

	end_time = time.time()
	logger.info("Completed OCR request at %s", end_time)
	elapsed = end_time - start_time
	logger.info("Total OCR roundtrip time: %.3f seconds", elapsed)

	return response

@app.route("/ocr/stream", methods=["POST"])
def ocr_stream():
	"""Streaming SSE endpoint for Sarvam OCR — yields one event per 10-page chunk."""
	import json as _json

	start_time = _log_ocr_request_stats()

	api_key  = request.form.get("api_key", "").strip()
	pdf_file = request.files.get("pdf_file")
	include_page_numbers   = request.form.get("include_page_numbers") == "yes"
	filter_headers_footers = request.form.get("filter_headers_footers") == "yes"
	page_number_start, page_number_step = _page_numbering_from_form()
	# set by the browser when resuming after a dropped connection
	try:
		start_page = max(int(request.form.get("start_page", 1)), 1)
	except ValueError:
		start_page = 1
	if start_page > 1:
		logger.info("Resuming OCR stream at page %d", start_page)

	if not api_key or not pdf_file:
		def _err():
			yield 'data: ' + _json.dumps({"type": "error", "status": 400, "message": "PDF and API key are required."}) + '\n\n'
		return Response(stream_with_context(_err()), mimetype="text/event-stream")

	td_obj = tempfile.TemporaryDirectory()
	pdf_path = Path(td_obj.name) / secure_filename(pdf_file.filename)
	pdf_file.save(pdf_path)

	pdf_stem = pdf_path.stem

	def generate():
		try:
			all_page_count = start_page - 1  # pages the client already has
			for chunk_idx, total_chunks, chunk_texts in stream_sarvam_ocr(pdf_path, api_key, include_page_numbers, filter_headers_footers, start_page,
					page_number_start=page_number_start, page_number_step=page_number_step):
				all_page_count += len(chunk_texts)
				payload = {
					"type":         "chunk",
					"index":        chunk_idx,
					"total":        total_chunks,
					"pages":        all_page_count,
					"text":         "\n".join(chunk_texts),
				}
				yield 'data: ' + _json.dumps(payload, ensure_ascii=False) + '\n\n'

			inr_to_usd = None
			try:
				fx = requests.get("https://api.frankfurter.dev/v1/latest?from=INR&to=USD", timeout=5).json()
				inr_to_usd = fx["rates"]["USD"]
			except Exception as e:
				logger.warning("FX lookup failed: %s", e)

			done_payload = {
				"type":        "done",
				"pages":       all_page_count,
				"inr_to_usd":  inr_to_usd,
				"filename":    f"{pdf_stem}-skrutable-sarvam-vision-ocr.txt",
			}
			yield 'data: ' + _json.dumps(done_payload) + '\n\n'

			logger.info("Pages processed: %d", all_page_count)
			logger.info("Total OCR stream time: %.3f seconds", time.time() - start_time)

		except GeneratorExit:
			# client went away (e.g. its machine slept); not an Exception subclass, so log it here
			logger.warning("OCR stream: client disconnected after %d pages", all_page_count)
			raise

		except RuntimeError as exc:
			logger.error("OCR stream failed: %s", exc)
			if str(exc) == "QUOTA_EXHAUSTED":
				msg = "Your Sarvam API key has no credits remaining. Add credits at dashboard.sarvam.ai."
				status = 402
			else:
				msg = f"OCR failed: {exc}"
				status = 500
			yield 'data: ' + _json.dumps({"type": "error", "status": status, "message": msg}) + '\n\n'

		except Exception as exc:
			import traceback
			logger.error("OCR stream failed: %s\n%s", exc, traceback.format_exc())
			yield 'data: ' + _json.dumps({"type": "error", "status": 500, "message": f"OCR failed: {exc}"}) + '\n\n'

		finally:
			td_obj.cleanup()

	response = Response(stream_with_context(generate()), mimetype="text/event-stream")
	response.headers["Cache-Control"] = "no-cache"
	response.headers["X-Accel-Buffering"] = "no"  # disable nginx proxy buffering
	return response


@app.route("/ocr_instructions")
def ocr_instructions():
	return render_template("ocr_instructions.html", max_size=MAX_CONTENT_LENGTH_MB)


@app.route('/api', methods=["GET"])
def api_landing():
	return render_template("api.html",
		back_end_version=BACK_END_VERSION,
		front_end_version=FRONT_END_VERSION,
	)

def _coerce_bool(value):
	"""Convert string booleans to real booleans, pass through others."""
	if isinstance(value, str):
		if value.lower() == 'true':
			return True
		elif value.lower() == 'false':
			return False
	return value

def api_response(result_text, **extra_fields):
	"""Content-negotiate: JSON if Accept header requests it, plain text otherwise."""
	if "application/json" in (request.headers.get("Accept") or ""):
		payload = {"result": result_text, **extra_fields}
		return jsonify(payload)
	return result_text

def get_inputs(required_args, request, optional_args=None):

	if required_args[0] != "input_text":
		return "The variable input_text should always be first in required_arg_list"

	json_data = request.get_json(silent=True)
	if not (request.form or json_data):
		return "Received neither form nor json input."

	data_source = dict(request.form or json_data)
	error_msg = (
		"Couldn't get all fields:\n" +
		f"required_args: {required_args}\n" +
		f"request.files {request.files}\n" +
  		"data_source (" + ("json" if json_data else "form") + f") {data_source}"
	)

	try:
		if request.files:
			input_file = request.files["input_file"]
			if input_file.content_length and input_file.content_length > MAX_CONTENT_LENGTH_MB * MB_SIZE:
				raise RequestEntityTooLarge(f"Upload exceeds {MAX_CONTENT_LENGTH_MB} MB limit")
			input_text = input_file.stream.read().decode('utf-8')
		else: # should all be in either form or json
			input_text = data_source["input_text"]
	except:
		return error_msg

	inputs = {"input_text": input_text}

	for arg in required_args[1:]:

		if arg not in data_source:
			return error_msg

		inputs[arg] = _coerce_bool(data_source[arg])

	# optional args: use default if not provided
	if optional_args:
		for arg, default in optional_args.items():
			if arg in data_source:
				inputs[arg] = _coerce_bool(data_source[arg])
			else:
				inputs[arg] = default

	return inputs

@app.route('/api/save-settings', methods=["POST"])
def api_save_settings():
	ensure_keys()
	form = request.form

	# Save select element settings
	for var_name in SELECT_ELEMENT_NAMES:
		if var_name in form:
			session[var_name] = form[var_name]

	# Save checkbox settings — only when a full sidebar save is being sent
	# (detected by the presence of from_scheme, which is always included by saveSettingsToSession)
	if "from_scheme" in form:
		scan_detail = form.getlist("scan_detail")
		for var_name in CHECKBOX_ELEMENT_NAMES:
			session[var_name] = 1 if var_name in scan_detail else 0

	for var_name in extra_option_names:
		if var_name in form:
			val = form[var_name]
			if val in ("true", "True", "1"):
				session[var_name] = 1
			elif val in ("false", "False", "0"):
				session[var_name] = 0
			else:
				session[var_name] = val

	session.modified = True
	return jsonify({"ok": True})

@app.route('/api/transliterate', methods=["GET", "POST"])
def api_transliterate():

	# assume that GET request is person surfing in browser
	if request.method == "GET":
		if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
			return jsonify({"error": "This endpoint accepts POST requests only."}), 405
		return render_template("errors/POSTonly.html")

	inputs = get_inputs(
		["input_text", "from_scheme", "to_scheme"],
		request,
		optional_args={"avoid_virama_indic_scripts": True, "avoid_virama_non_indic_scripts": False, "preserve_anunasika": True, "preserve_dandas": False},
	)
	if isinstance(inputs, str):
		if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
			return jsonify({"error": inputs}), 400
		return inputs # == error_msg

	resolved, detected, confidence = resolve_from_scheme(inputs["input_text"], inputs["from_scheme"])
	result = do_transliterate(
		inputs["input_text"],
		from_scheme=resolved,
		to_scheme=inputs["to_scheme"],
		avoid_virama_indic_scripts=inputs["avoid_virama_indic_scripts"],
		avoid_virama_non_indic_scripts=inputs["avoid_virama_non_indic_scripts"],
		preserve_anunasika=inputs["preserve_anunasika"],
		preserve_dandas=inputs["preserve_dandas"],
	)
	return api_response(result, detected_scheme=detected, detection_confidence=confidence)

@app.route('/api/scan', methods=["GET", "POST"])
def api_scan():

	if request.method == "GET":
		if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
			return jsonify({"error": "This endpoint accepts POST requests only."}), 405
		return render_template("errors/POSTonly.html")

	inputs = get_inputs(
		[	"input_text",
			"from_scheme",
			"show_weights",
			"show_morae",
			"show_gaRas",
			"show_alignment"
		],
		request
	)
	if isinstance(inputs, str):
		if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
			return jsonify({"error": inputs}), 400
		return inputs # == error_msg

	resolved, detected, confidence = resolve_from_scheme(inputs["input_text"], inputs["from_scheme"])
	result, V = do_scan(
		inputs["input_text"],
		from_scheme=resolved,
		show_weights=inputs["show_weights"],
		show_morae=inputs["show_morae"],
		show_gaRas=inputs["show_gaRas"],
		show_alignment=inputs["show_alignment"],
	)

	return api_response(result, detected_scheme=detected, detection_confidence=confidence,
		text_syllabified=V.text_syllabified,
		syllable_weights=V.syllable_weights,
		morae_per_line=V.morae_per_line,
		gaRa_abbreviations=V.gaRa_abbreviations,
	)

@app.route('/api/identify-meter', methods=["GET", "POST"])
def api_identify_meter():

	if request.method == "GET":
		if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
			return jsonify({"error": "This endpoint accepts POST requests only."}), 405
		return render_template("errors/POSTonly.html")

	inputs = get_inputs(
		[	"input_text",
			"from_scheme",
			"show_weights",
			"show_morae",
			"show_gaRas",
			"show_alignment",
			"resplit_option"
		],
		request
	)

	if isinstance(inputs, str):
		if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
			return jsonify({"error": inputs}), 400
		return inputs # == error_msg

	resolved, detected, confidence = resolve_from_scheme(inputs["input_text"], inputs["from_scheme"])
	summary, meter_label_hk, melody_options_list, V = do_identify_meter(
		inputs["input_text"],
		from_scheme=resolved,
		resplit_option=inputs["resplit_option"],
		show_weights=inputs["show_weights"],
		show_morae=inputs["show_morae"],
		show_gaRas=inputs["show_gaRas"],
		show_alignment=inputs["show_alignment"],
	)

	return api_response(summary, meter_label=meter_label_hk, melody_options=melody_options_list,
		detected_scheme=detected, detection_confidence=confidence,
		meter_label_full=V.meter_label,
		identification_score=V.identification_score,
		text_syllabified=V.text_syllabified,
		syllable_weights=V.syllable_weights,
		morae_per_line=V.morae_per_line,
		gaRa_abbreviations=V.gaRa_abbreviations,
		mAtragaNa_abbreviations=V.mAtragaNa_abbreviations,
		diagnostic=serialize_diagnostic(V.diagnostic),
		alternatives=serialize_alternatives(V),
	)


# --- AI recitation (local-only experiment; see docs/recitation.md) ---
# Offered only when the server is started with ./launch.sh --recite, which sets
# SKRUTABLE_RECITATION. The Dockerfiles never set it, so the public site never
# shows it, and its libraries (google-genai, pyworld) are not in requirements.in.
RECITATION_ENABLED = bool(os.environ.get("SKRUTABLE_RECITATION"))

@app.context_processor
def inject_recitation_flag():
	if not RECITATION_ENABLED:
		return {"recitation_available": False}
	import recitation
	return {
		"recitation_available": True, "recitation_voices": recitation.VOICES,
		"recitation_default_voice": recitation.DEFAULT_VOICE,
		# whether a key on the server (.env) can stand in for the user's own
		"recitation_server_key": bool(os.environ.get("GEMINI_API_KEY")),
	}

if RECITATION_ENABLED:

	@app.route('/api/recite', methods=["POST"])
	def api_recite():
		"""Run _recite, answering in JSON even when something unexpected breaks."""
		try:
			return _recite()
		except ImportError as e:
			return jsonify({"error": f"Missing package for recitation: {e.name or e}. Run pip install -r requirements-recite.txt."}), 500
		except Exception as e:
			import traceback
			traceback.print_exc()
			return jsonify({"error": f"Recitation broke: {type(e).__name__}: {e} (traceback in the terminal)"}), 500

	def _recite_sargam(plan, V, form, input_text, from_scheme):
		"""
		The sargam recitation: Gemini chants the reciter's note names for this
		verse (one name per note, so a syllable sung on two notes gives two),
		and correct_sargam gives each name the reciter's pitch and timing.
		Returns JSON with style_prompt, notes, audio_wav_base64 (Gemini's
		audio) and corrected_wav_base64 (the finished recitation), the last
		two null without a key.
		"""
		import base64
		import recitation
		_, weights_lines = recitation.scansion_lines(V, T)
		note_lines = recitation.sargam_notes(plan, weights_lines)
		prompt = recitation.build_sargam_prompt(note_lines)
		result = {"style_prompt": prompt, "notes": [], "audio_wav_base64": None, "corrected_wav_base64": None}
		api_key = form.get("api_key", "").strip() or None
		if not (api_key or os.environ.get("GEMINI_API_KEY")):
			result["notes"].append("No Gemini API key was given, so only the prompt was made.")
			return jsonify(result)
		voice = form.get("voice") or recitation.DEFAULT_VOICE
		try:
			wav = recitation.synthesize(recitation.sargam_text(note_lines), prompt, voice=voice, api_key=api_key)
		except Exception as e:
			return jsonify({**result, "error": f"Gemini failed: {e}"}), 502
		result["audio_wav_base64"] = base64.b64encode(wav).decode("ascii")
		# Kept on disk like the verse takes, so it can be re-corrected later.
		import json
		from datetime import datetime
		from zoneinfo import ZoneInfo
		stamp = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d_%H%M%S")
		take = os.path.join(tempfile.gettempdir(), "skrutable-recite-takes", stamp + "-sargam")
		os.makedirs(take, exist_ok=True)
		with open(os.path.join(take, "gemini.wav"), "wb") as f:
			f.write(wav)
		with open(os.path.join(take, "take.json"), "w", encoding="utf-8") as f:
			json.dump({
				"kind": "sargam", "input_text": input_text, "from_scheme": from_scheme,
				"melody_key": form.get("melody_key", ""), "reciter": form.get("reciter", ""), "voice": voice,
			}, f, ensure_ascii=False, indent=1)
		try:
			fixed, fix_notes = recitation.correct_sargam(wav, note_lines, plan)
		except ValueError as e:
			result["notes"].append(f"No pitch-corrected version: {e}")
			return jsonify(result)
		with open(os.path.join(take, "corrected.wav"), "wb") as f:
			f.write(fixed)
		print(f"[recite] saved this sargam take in {take}", file=sys.stderr)
		result["corrected_wav_base64"] = base64.b64encode(fixed).decode("ascii")
		result["notes"] += fix_notes
		return jsonify(result)

	def _recite():
		"""
		Recite input_text in the style of one single-voice model recording.

		Form fields: input_text, from_scheme; the recording, either melody_key
		(the meter's HK label, as the melody player uses it) with reciter, or
		an uploaded file `recording`; and optionally reference_text (the words
		the recording sings), voice, api_key (the user's own Gemini key, used
		for this request only and never stored; GEMINI_API_KEY on the server
		is the fallback), and action "prompt" to skip Gemini, or "sargam" to
		recite the reciter's note names instead of the verse (_recite_sargam).
		With no key at all, only the prompt comes back.

		Returns JSON with style_prompt, notes, sa_hz,
		audio_wav_base64 (Gemini's audio, null unless Gemini was called),
		corrected_wav_base64 (that audio moved onto the reciter's melody),
		sargam (the reciter's svaras under this verse's syllables, as text) and
		graph (pitch per syllable for the page's graph; see pitch_graph).
		"""
		import base64
		import recitation
		form = request.form
		action = form.get("action", "recite")
		input_text = form.get("input_text", "").strip()
		reference_text = form.get("reference_text", "").strip()
		upload = request.files.get("recording")
		if not input_text:
			return jsonify({"error": "Need a verse in the text box."}), 400

		with tempfile.TemporaryDirectory() as tmp:
			if upload and upload.filename:
				audio_path = os.path.join(tmp, "recording" + Path(upload.filename).suffix.lower())
				upload.save(audio_path)
			else:
				melody_key, reciter = form.get("melody_key", ""), form.get("reciter", "")
				if not (melody_key and reciter):
					return jsonify({"error": "Pick a reciter in the melody player, or upload a recording."}), 400
				audio_path = recitation.recording_path("assets", melody_key, reciter)
				if not os.path.exists(audio_path):
					return jsonify({"error": f"No recording found at {audio_path}."}), 404
				# The words the reciter sings, if kept beside the recording
				# (same name, .txt), so it is cut by its own syllables.
				text_path = os.path.splitext(audio_path)[0] + ".txt"
				if not reference_text and os.path.exists(text_path):
					with open(text_path, encoding="utf-8") as f:
						reference_text = f.read().strip()

			def scan(text):
				scheme, _, _ = resolve_from_scheme(text, form.get("from_scheme", "Auto") if text == input_text else "Auto")
				return scheme, MI.identify_meter(text, from_scheme=scheme)

			try:
				from_scheme, V = scan(input_text)
				if not (upload and upload.filename):
					meter_label_hk = T.transliterate(V.meter_label.split(" ")[0], from_scheme="IAST", to_scheme="HK")
					if meter_label_hk != form.get("melody_key"):
						return jsonify({"error": f"This verse reads as {V.meter_label}, but the recording is {form.get('melody_key')}."}), 400
				reference_V = scan(reference_text)[1] if reference_text else None
				plan = recitation.plan_recitation(V, audio_path, T, reference_V=reference_V)
			except ValueError as e:
				return jsonify({"error": str(e)}), 422

		if action == "sargam":
			return _recite_sargam(plan, V, form, input_text, from_scheme)

		audio_b64 = corrected_b64 = None
		notes = list(plan.notes)
		syllable_lines, weights_lines = recitation.scansion_lines(V, T)
		detail = {}  # filled by correct_pitch, for the graph
		if action == "prompt":
			pass
		elif not (form.get("api_key", "").strip() or os.environ.get("GEMINI_API_KEY")):
			notes.append("No Gemini API key was given, so only the prompt was made. It can be pasted into AI Studio.")
		else:
			# Gemini gets the verse in Devanagari, one line per pāda.
			verse_dev = T.transliterate(V.text_cleaned, from_scheme=from_scheme, to_scheme="DEV")
			try:
				wav = recitation.synthesize(
					verse_dev, plan.style_prompt, voice=form.get("voice") or recitation.DEFAULT_VOICE,
					api_key=form.get("api_key", "").strip() or None,
				)
			except Exception as e:
				return jsonify({"error": f"Gemini failed: {e}", "style_prompt": plan.style_prompt, "notes": notes}), 502
			audio_b64 = base64.b64encode(wav).decode("ascii")
			# Gemini doesn't follow the named notes, so also move its audio
			# onto the reciter's melody. Optional: skipped if pyworld is missing.
			try:
				# Keep every take on disk, each in its own folder with what made
				# it, so takes can be listened to, sent on, or re-corrected
				# later without calling Gemini again.
				import json
				from datetime import datetime
				from zoneinfo import ZoneInfo
				stamp = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d_%H%M%S")
				take = os.path.join(tempfile.gettempdir(), "skrutable-recite-takes", stamp)
				os.makedirs(take, exist_ok=True)
				with open(os.path.join(take, "gemini.wav"), "wb") as f:
					f.write(wav)
				with open(os.path.join(take, "take.json"), "w", encoding="utf-8") as f:
					json.dump({
						"input_text": input_text, "from_scheme": from_scheme,
						"melody_key": form.get("melody_key", ""), "reciter": form.get("reciter", ""),
						"reference_text": reference_text, "voice": form.get("voice") or recitation.DEFAULT_VOICE,
					}, f, ensure_ascii=False, indent=1)
				fixed, fix_notes = recitation.correct_pitch(wav, weights_lines, plan, detail=detail)
				with open(os.path.join(take, "corrected.wav"), "wb") as f:
					f.write(fixed)
				print(f"[recite] saved this take in {take}", file=sys.stderr)
				corrected_b64 = base64.b64encode(fixed).decode("ascii")
				notes += fix_notes
			except ImportError:
				notes.append("Install pyworld for a pitch-corrected version (see docs/recitation.md).")
			except ValueError as e:
				notes.append(f"No pitch-corrected version: {e}")

		return jsonify({
			"style_prompt": plan.style_prompt,
			"notes": notes,
			"sa_hz": round(plan.sa_hz, 1),
			"audio_wav_base64": audio_b64,
			"corrected_wav_base64": corrected_b64,
			"sargam": recitation.sargam_for_verse(plan, syllable_lines, weights_lines),
			"graph": recitation.pitch_graph(plan, syllable_lines, weights_lines, detail),
		})


@app.route('/api/split', methods=["GET", "POST"])
def api_split():

	if request.method == "GET":
		if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
			return jsonify({"error": "This endpoint accepts POST requests only."}), 405
		return render_template("errors/POSTonly.html")

	inputs = get_inputs(
		["input_text", "from_scheme", "to_scheme"],
		request,
		optional_args={
			"splitter_model": "dharmamitra_2024_sept",
			"preserve_compound_hyphens": True,
			"preserve_punctuation": True,
			"avoid_virama_indic_scripts": True,
			"avoid_virama_non_indic_scripts": False,
			"preserve_dandas": False,
		},
	)

	if isinstance(inputs, str):
		if request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json':
			return jsonify({"error": inputs}), 400
		return inputs # == error_msg

	resolved, detected, confidence = resolve_from_scheme(inputs["input_text"], inputs["from_scheme"])
	try:
		result = do_split(
			inputs["input_text"],
			from_scheme=resolved,
			to_scheme=inputs["to_scheme"],
			splitter_model=inputs["splitter_model"],
			preserve_compound_hyphens=inputs["preserve_compound_hyphens"],
			preserve_punctuation=inputs["preserve_punctuation"],
			avoid_virama_indic_scripts=inputs["avoid_virama_indic_scripts"],
			avoid_virama_non_indic_scripts=inputs["avoid_virama_non_indic_scripts"],
			preserve_dandas=inputs["preserve_dandas"],
		)
	except HTTPError as e:
		status = e.response.status_code if e.response is not None else 502
		model = inputs["splitter_model"]
		return jsonify({"error": f"Upstream splitting service ({model}) returned {status}. "
			"The service may be temporarily unavailable. "
			"You can try again later or switch to a different splitter model in Settings."}), 502

	return api_response(result, detected_scheme=detected, detection_confidence=confidence)


@app.route('/reset')
def reset_variables():
	session.clear()
	return redirect("/")

# Example data (used both server-side and passed to JS)
EXAMPLES = {
	"1": {
		"text_input": "dharmakṣetre kurukṣetre samavetā yuyutsavaḥ /\nmāmakāḥ pāṇḍavāś caiva kim akurvata sañjaya //",
		"text_output": "धर्मक्षेत्रे कुरुक्षेत्रे समवेता युयुत्सवः /\nमामकाः पाण्डवाश्चैव किमकुर्वत सञ्जय //",
		"from_scheme": "IAST", "to_scheme": "DEV",
		"skrutable_action": "transliterate",
		"meter_label": "", "melody_options": [],
	},
	"2": {
		"text_input": "धात्वर्थं बाधते कश्चित् कश्चित् तमनुवर्तते |\nतमेव विशिनष्ट्यन्य उपसर्गगतिस्त्रिधा ||",
		"text_output": "gggglggl    {m: 14}    [8: mrgl]\ngglllglg    {m: 12}    [8: tslg]\nlglllggl    {m: 11}    [8: jsgl]\nllgllglg    {m: 11}    [8: sslg]\n\n    dhā    tva  rthaṃ     bā    dha     te     ka    ści\n      g      g      g      g      l      g      g      l\n    tka    ści    tta     ma     nu     va    rta     te\n      g      g      l      l      l      g      l      g\n     ta     me     va     vi     śi     na   ṣṭya    nya\n      l      g      l      l      l      g      g      l\n      u     pa     sa    rga     ga     ti   stri    dhā\n      l      l      g      l      l      g      l      g\n\nanuṣṭubh (1,2: pathyā, 3,4: pathyā)",
		"from_scheme": "DEV", "to_scheme": "IAST",
		"skrutable_action": "identify meter",
		"meter_label": "anuSTubh",
		"melody_options": ["Madhura Godbole", "H.V. Nagaraja Rao", "Shatavadhani Ganesh", "Diwakar Acarya"],
	},
	"3": {
		"text_input": "तव करकमलस्थां स्फाटिकीमक्षमालां , नखकिरणविभिन्नां दाडिमीबीजबुद्ध्या |\nप्रतिकलमनुकर्षन्येन कीरो निषिद्धः , स भवतु मम भूत्यै वाणि ते मन्दहासः ||",
		"text_output": "tava kara kamala sthām sphāṭikīm akṣa mālām , nakha kiraṇa vibhinnām dāḍimī bīja buddhyā |\npratikalam anukarṣan yena kīraḥ niṣiddhaḥ , sa bhavatu mama bhūtyai vāṇi te manda hāsaḥ ||",
		"from_scheme": "DEV", "to_scheme": "IAST",
		"skrutable_action": "split",
		"meter_label": "",
		"melody_options": [],
	},
	"3b": {
		"text_input": "तव करकमलस्थां स्फाटिकीमक्षमालां , नखकिरणविभिन्नां दाडिमीबीजबुद्ध्या |\nप्रतिकलमनुकर्षन्येन कीरो निषिद्धः , स भवतु मम भूत्यै वाणि ते मन्दहासः ||",
		"text_output": "llllllggglgglgg    {m: 22}    [15: nnmyy]\nllllllggglgglgg    {m: 22}    [15: nnmyy]\nllllllggglgglgg    {m: 22}    [15: nnmyy]\nllllllggglgglgg    {m: 22}    [15: nnmyy]\n\n     ta     va     ka     ra     ka     ma     la  sthāṃ   sphā     ṭi     kī     ma    kṣa     mā    lāṃ\n      l      l      l      l      l      l      g      g      g      l      g      g      l      g      g\n     na    kha     ki     ra     ṇa     vi    bhi   nnāṃ     dā     ḍi     mī     bī     ja     bu  ddhyā\n      l      l      l      l      l      l      g      g      g      l      g      g      l      g      g\n    pra     ti     ka     la     ma     nu     ka    rṣa    nye     na     kī     ro     ni     ṣi  ddhaḥ\n      l      l      l      l      l      l      g      g      g      l      g      g      l      g      g\n     sa    bha     va     tu     ma     ma    bhū   tyai     vā     ṇi     te     ma    nda     hā    saḥ\n      l      l      l      l      l      l      g      g      g      l      g      g      l      g      g\n\nmālinī [15: nnmyy]",
		"from_scheme": "DEV", "to_scheme": "IAST",
		"skrutable_action": "identify meter",
		"meter_label": "mAlinI",
		"melody_options": ["Madhura Godbole", "Sadananda Das", "H.V. Nagaraja Rao", "Shatavadhani Ganesh"],
	},
}

# Backward-compat redirects for old example URLs
@app.route('/ex1')
def ex1():
	return redirect("/?example=1")

@app.route('/ex2')
def ex2():
	return redirect("/?example=2")

@app.route('/ex3')
def ex3():
	return redirect("/?example=3")

@app.route('/ex3b')
def ex3b():
	return redirect("/?example=3b")

@app.route('/about')
def about_page():
	return render_template(
		"about.html",
		back_end_version=BACK_END_VERSION,
		front_end_version=FRONT_END_VERSION,
	)

@app.route('/help')
def help_page():
	return render_template("help.html")

@app.route('/upload_file_help')
def upload_file_help_page():
	return render_template("upload_file_help.html")

@app.route('/settings')
def settings_page():
	ensure_keys()
	session_kwargs = {k: session[k] for k in extra_option_names if k in session}
	return render_template("settings.html", **session_kwargs)

@app.route('/updates')
def updates_page():
	return render_template("updates.html")

@app.route('/scanGRETIL')
def scanGRETIL_page():
	return render_template("scanGRETIL.html")

@app.route('/scanGRETILresults')
def scanGRETILresults_page():
	return render_template(	"scanGRETILresults.html",
		parent_dir = "https://raw.githubusercontent.com/tylergneill/skrutable_front_end/main/assets/meter_analyses/",
		dir1 = "1_input_raw",
		dir2 = "2_input_cleaned",
		dir3 = "3_output_raw",
		dir4 = "4_output_cleaned",
		dir5 = "5_tallies",
		dir6 = "6_notes"
		)

@app.route('/reciters')
def reciters_page():
	return render_template("reciters.html")

def prep_Apte_query(IAST_string):
	dev_query = T.transliterate(IAST_string, from_scheme='IAST', to_scheme='DEV')
	while dev_query[-1] == chr(0x94d): dev_query = dev_query[:-1] # remove final Devanagari virāma(s) (U+094d)
	chicago_url = "https://dsal.uchicago.edu/cgi-bin/app/apte_query.py?qs=%s&searchhws=yes&matchtype=default" % dev_query
	return chicago_url

@app.route('/ChicagoApteIAST') # hidden endpoint
def chicago_apte_iast():
	iast_query = request.args.get('query')
	chicago_url = prep_Apte_query(iast_query)
	return redirect(chicago_url)

if __name__ == '__main__':
    app.run(debug=True, port=5012)