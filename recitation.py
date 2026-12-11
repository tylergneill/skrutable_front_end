"""
AI recitation (local-only experiment): recite a verse in the style of a model recording.

The idea, in three steps:

1. **Hear the model recording.** Track the reciter's pitch (pYIN, via librosa),
   find their pauses, and cut the recording into syllables using Skrutable's
   scansion of the same meter. Each syllable gets a sargam name (Sa, Re, Ga …)
   relative to the reciter's own Sa, plus a glide ("Ga→Re") where the pitch
   moves within it.
2. **Write a style prompt** for the new verse: its syllables, long or short
   from Skrutable's scansion, each paired with the svara the reciter sang at
   the same position in the meter. A shared meter is what makes this
   position-for-position mapping valid.
3. **Ask Gemini's speech model** (gemini-3.8-flash-tts) to chant the new verse
   with that style prompt, and hand back the WAV it returns.

Steps 1 and 2 run fully locally and need no key; the prompt they produce can
also be pasted into Google AI Studio by hand. Step 3 needs a Gemini API key in
the GEMINI_API_KEY environment variable.

This module is only imported when the server is started with
`./launch.sh --recite` (see docs/recitation.md). Its two extra libraries,
librosa and google-genai, are deliberately NOT in requirements.in, so the
Docker images and the public site never carry them.

Why pYIN and not Spotify's Basic Pitch (which Unbraid uses): a recitation is a
single voice, where a pitch tracker built for one voice is the better fit, and
it follows glides between notes. Basic Pitch's Python package also needs
TensorFlow ≤ 2.15, which does not install on Python 3.14.
"""

import base64
import math
import re
from dataclasses import dataclass, field

import numpy as np

# --- Tunable settings --------------------------------------------------------

# Pitch tracking. Basic Pitch-style mono 22.05 kHz input; fmin/fmax cover
# low male to high female chanting voices.
SAMPLE_RATE = 22050
HOP_LENGTH = 256
F0_MIN_HZ = 65.0
F0_MAX_HZ = 700.0

# An unvoiced stretch at least this long is a pause (end of a pāda or a yati).
MIN_PAUSE_SECONDS = 0.2

# Relative length of a light (laghu) and heavy (guru) syllable, in beats.
BEATS = {"l": 1.0, "g": 2.0}

# A syllable just before a pause is stretched by this factor (chanters linger there).
PHRASE_FINAL_STRETCH = 1.5

# When the recording's own text is not given, the recording is assumed to cover
# the whole verse, its first half, or its first line, whichever implies a
# speaking rate closest to this (syllables per second of voiced chanting).
TYPICAL_SYLLABLES_PER_SECOND = 2.1

# A syllable "glides" when its start and end pitch differ by at least this many semitones.
GLIDE_SEMITONES = 1.5

# Sargam names for the twelve semitones above Sa. Lowercase = komal (flat);
# "Ma'" = tīvra (sharp) Ma. This is the common Hindustani convention.
SARGAM = ["Sa", "re", "Re", "ga", "Ga", "ma", "Ma'", "Pa", "dha", "Dha", "ni", "Ni"]

GEMINI_TTS_MODEL = "gemini-3.8-flash-tts"
DEFAULT_VOICE = "Charon"
# A few of Gemini's 30 prebuilt voices, offered in the UI. Any of the 30 works.
VOICES = ["Charon", "Kore", "Fenrir", "Aoede", "Orus", "Leda", "Puck", "Zephyr"]


# --- Data --------------------------------------------------------------------

@dataclass
class SyllableSvara:
	"""What the reciter sang on one syllable of the model recording."""
	start: float  # seconds into the recording
	end: float
	pitch_start: float | None  # Hz, median over the syllable's first half; None if unvoiced
	pitch_end: float | None  # Hz, median over its second half
	svara: str = ""  # e.g. "Ga" or "Ga→Re"; "" if unvoiced


@dataclass
class RecitationPlan:
	"""Everything worked out before calling Gemini, kept for display and debugging."""
	style_prompt: str
	sa_hz: float
	reference_syllables: list[SyllableSvara]
	coverage: str  # how much of the verse the recording was taken to cover
	notes: list[str] = field(default_factory=list)  # diagnostics worth showing the user


# --- Step 1: hear the model recording ----------------------------------------

def track_pitch(audio_path):
	"""
	Return (times, f0) for a recording: frame times in seconds, and the pitch in
	Hz at each frame (NaN where nothing is sung).
	"""
	import librosa  # local-only dependency, imported on first use
	y, sr = librosa.load(audio_path, sr=SAMPLE_RATE, mono=True)
	f0, _voiced_flag, _voiced_prob = librosa.pyin(
		y, fmin=F0_MIN_HZ, fmax=F0_MAX_HZ, sr=sr, frame_length=2048, hop_length=HOP_LENGTH,
	)
	times = librosa.times_like(f0, sr=sr, hop_length=HOP_LENGTH)
	return times, f0


def find_sung_segments(times, f0, min_pause=MIN_PAUSE_SECONDS):
	"""
	Split the recording into stretches of chanting separated by pauses.

	Returns a list of (start, end) in seconds. Leading and trailing silence is
	dropped; unvoiced gaps shorter than `min_pause` (consonants, breaths
	between syllables) stay inside a segment.
	"""
	voiced = ~np.isnan(f0)
	if not voiced.any():
		return []
	segments = []
	seg_start = None
	last_voiced = None
	for t, v in zip(times, voiced):
		if v:
			if seg_start is None:
				seg_start = t
			elif t - last_voiced >= min_pause:
				segments.append((seg_start, last_voiced))
				seg_start = t
			last_voiced = t
	segments.append((seg_start, last_voiced))
	return segments


def _beats(weights, pause_after):
	"""Beats per syllable, stretching the syllable before each pause."""
	return [
		BEATS[w] * (PHRASE_FINAL_STRETCH if i in pause_after else 1.0)
		for i, w in enumerate(weights)
	]


def place_pauses(segment_seconds, weights):
	"""
	Decide after which syllable each pause in the recording falls.

	Every sung segment gets a contiguous run of syllables. The runs are chosen
	by dynamic programming over all ways of cutting the verse, so that each
	segment's length best matches its syllables' beats at one steady tempo:
	the sum of (segment seconds − tempo × segment beats)² is made as small as
	possible. The syllable before each pause counts as stretched, as chanted.

	Returns the index of the last syllable of every segment but the last.
	"""
	n, n_segments = len(weights), len(segment_seconds)
	beats = np.array([BEATS[w] for w in weights])
	prefix = np.concatenate([[0.0], np.cumsum(beats)])
	extra = PHRASE_FINAL_STRETCH - 1  # extra beats, as a fraction of the run's last syllable
	tempo = sum(segment_seconds) / (beats.sum() + extra * beats.mean() * n_segments)  # seconds per beat

	def run_cost(k, first, last):
		run_beats = prefix[last + 1] - prefix[first] + extra * beats[last]
		return (segment_seconds[k] - tempo * run_beats) ** 2

	# best[k][i]: least cost of giving segments 0..k the syllables 0..i; back: where segment k-1 ended
	best = np.full((n_segments, n), np.inf)
	back = np.zeros((n_segments, n), dtype=int)
	for i in range(n):
		best[0][i] = run_cost(0, 0, i)
	for k in range(1, n_segments):
		for i in range(k, n):
			for j in range(k - 1, i):
				cost = best[k - 1][j] + run_cost(k, j + 1, i)
				if cost < best[k][i]:
					best[k][i], back[k][i] = cost, j
	pause_after = []
	i = n - 1
	for k in range(n_segments - 1, 0, -1):
		i = int(back[k][i])
		pause_after.append(i)
	return sorted(pause_after)


def cut_into_syllables(segments, weights_lines):
	"""
	Give each syllable a time span. `weights_lines` holds "l"/"g" strings, one
	per line of the text the recording covers.

	Pauses are matched to syllable boundaries first. When the number of sung
	segments is a multiple of the number of lines (say 8 segments for 4
	lines, a pause at each line end and one at each yati), every so-many-th
	pause is taken as a line end and the rest are placed within their line;
	otherwise all are placed across the whole text (place_pauses). Then each
	segment is shared out among its syllables in proportion to their beats.
	This assumes the even pulse of metrical chanting.

	Returns (spans, pause_after): a (start, end) per syllable, and the index
	of the last syllable before each pause.
	"""
	weights = "".join(weights_lines)
	n = len(weights)
	seconds = [end - start for start, end in segments]
	n_lines = len(weights_lines)
	if len(segments) >= n_lines and len(segments) % n_lines == 0:
		per_line = len(segments) // n_lines
		pause_after = []
		offset = 0
		for li, line in enumerate(weights_lines):
			line_seconds = seconds[li * per_line:(li + 1) * per_line]
			pause_after += [offset + i for i in place_pauses(line_seconds, line)]
			offset += len(line)
			if li < n_lines - 1:
				pause_after.append(offset - 1)
		pause_after.sort()
	else:
		pause_after = place_pauses(seconds, weights)

	# Share each segment out among its syllables.
	beats = _beats(weights, set(pause_after))
	spans = []
	first = 0
	for k, (seg_start, seg_end) in enumerate(segments):
		last = pause_after[k] if k < len(pause_after) else n - 1
		seg_beats = beats[first:last + 1]
		seconds_per_beat = (seg_end - seg_start) / sum(seg_beats)
		t = seg_start
		for b in seg_beats:
			spans.append((t, t + b * seconds_per_beat))
			t += b * seconds_per_beat
		first = last + 1
	return spans, pause_after


def _median_pitch(times, f0, start, end):
	mask = (times >= start) & (times < end) & ~np.isnan(f0)
	return float(np.median(f0[mask])) if mask.any() else None


def measure_syllables(times, f0, spans):
	"""Pitch at the start and end of each syllable span (medians over each half)."""
	result = []
	for start, end in spans:
		mid = (start + end) / 2
		result.append(SyllableSvara(
			start=float(start), end=float(end),
			pitch_start=_median_pitch(times, f0, start, mid),
			pitch_end=_median_pitch(times, f0, mid, end),
		))
	return result


def estimate_sa(syllables, phrase_ends):
	"""
	The reciter's Sa, estimated from where their phrases come to rest.

	Each phrase (a stretch before a pause, and the last one) usually ends on
	Sa, so the pitch shared by the most phrase endings, ignoring octave, is
	taken as Sa. Its octave is then set so that the median sung pitch falls
	between low Pa and Pa. If the estimate is off, every svara name shifts by
	the same interval but the shape of the melody stays right.
	"""
	endings = [syllables[i].pitch_end or syllables[i].pitch_start for i in phrase_ends]
	endings = [hz for hz in endings if hz]
	if not endings:
		raise ValueError("No sung pitch found in the recording.")
	semis = [12 * math.log2(hz / 440.0) for hz in endings]

	def agreement(c):
		return sum(1 for s in semis if abs((s - c + 6) % 12 - 6) <= 0.5)

	tonic = max(reversed(semis), key=agreement)  # ties go to the latest ending
	sung = [s.pitch_start or s.pitch_end for s in syllables if s.pitch_start or s.pitch_end]
	median = float(np.median(sung))
	sa = 440.0 * 2 ** (tonic / 12)
	while median < sa * 2 ** (-5 / 12):
		sa /= 2
	while median >= sa * 2 ** (7 / 12):
		sa *= 2
	return sa


def sargam_name(hz, sa_hz):
	"""Name a pitch relative to Sa, e.g. "Ga", "low Ni", "high Sa"."""
	semitones = round(12 * math.log2(hz / sa_hz))
	octave, step = divmod(semitones, 12)
	name = SARGAM[step]
	if octave < 0:
		return "low " + name
	if octave > 0:
		return "high " + name
	return name


def name_svaras(syllables, sa_hz):
	"""Fill in each syllable's svara: one name, or "A→B" where the pitch glides."""
	for s in syllables:
		if not (s.pitch_start or s.pitch_end):
			s.svara = ""
			continue
		a = s.pitch_start or s.pitch_end
		b = s.pitch_end or s.pitch_start
		if abs(12 * math.log2(b / a)) >= GLIDE_SEMITONES and sargam_name(a, sa_hz) != sargam_name(b, sa_hz):
			s.svara = f"{sargam_name(a, sa_hz)}→{sargam_name(b, sa_hz)}"
		else:
			s.svara = sargam_name((a * b) ** 0.5, sa_hz)


def choose_coverage(segments, weights_lines, reference_given):
	"""
	Decide how much of the verse the model recording covers.

	With the recording's own text given, it covers exactly that text. Without
	it, guess between the whole verse, its first half and its first line, by
	which one implies a chanting rate closest to TYPICAL_SYLLABLES_PER_SECOND.

	Returns (label, the covered lines' weights strings).
	"""
	if reference_given:
		return "the recording's own text", weights_lines
	sung_seconds = sum(end - start for start, end in segments)
	n_lines = len(weights_lines)
	options = [("whole verse", weights_lines)]
	if n_lines >= 2 and n_lines % 2 == 0:
		options.append(("first half-verse", weights_lines[: n_lines // 2]))
	if n_lines >= 2:
		options.append(("first line", weights_lines[:1]))

	def rate(option):
		return sum(len(w) for w in option[1]) / sung_seconds

	return min(options, key=lambda o: abs(rate(o) - TYPICAL_SYLLABLES_PER_SECOND))


def hear_reference(audio_path, weights_lines, reference_given=False):
	"""
	Step 1 end to end: syllable-by-syllable svaras of a model recording.

	`weights_lines` is the scansion ("l"/"g" per syllable, one string per line)
	of the recording's own text if known, otherwise of the new verse, which in
	a fixed-pattern meter is the same thing.
	"""
	times, f0 = track_pitch(audio_path)
	segments = find_sung_segments(times, f0)
	if not segments:
		raise ValueError("No chanting found in the recording.")
	coverage, covered_lines = choose_coverage(segments, weights_lines, reference_given)
	weights = "".join(covered_lines)
	if len(segments) > len(weights):
		raise ValueError(
			f"The recording has {len(segments)} sung stretches but only {len(weights)} syllables were expected; "
			"it may hold more than one verse, or speech before the verse."
		)
	spans, pause_after = cut_into_syllables(segments, covered_lines)
	syllables = measure_syllables(times, f0, spans)
	sa_hz = estimate_sa(syllables, pause_after + [len(syllables) - 1])
	name_svaras(syllables, sa_hz)
	return syllables, sa_hz, coverage, len(segments)


# --- Step 2: write the style prompt ------------------------------------------

def build_style_prompt(syllable_lines, weights_lines, svaras):
	"""
	Write the style instruction for Gemini.

	`syllable_lines` and `weights_lines` describe the NEW verse (from
	Skrutable's scansion); `svaras` is the reference melody, one entry per
	reference syllable, reused from the start where the new verse is longer
	(a half-verse tune repeats for the second half).

	The wording follows a prompt that worked well in AI Studio: an
	overall manner, the long/short rule, then each line written out. This
	function is the one place to change it.
	"""
	lines_out = []
	position = 0
	for syls, weights in zip(syllable_lines, weights_lines):
		parts = []
		for syl, w in zip(syls, weights):
			svara = svaras[position % len(svaras)] if svaras else ""
			length = "long" if w == "g" else "short"
			parts.append(f"{syl} ({length}{', ' + svara if svara else ''})")
			position += 1
		lines_out.append(" · ".join(parts))
	numbered = "\n".join(f"Line {i + 1}: {line}" for i, line in enumerate(lines_out))
	return (
		"Chant this Sanskrit verse slowly and steadily, like a pandit reciting a stotra, "
		"following the melody given below. A long syllable gets two beats, a short syllable "
		"gets one. Keep the beat even and never rush the short syllables. Pause briefly where "
		"the text breaks a line, and longer at the end of each half-verse.\n\n"
		"Each syllable is listed with its length and the svara (sargam note, relative to the "
		"reciter's Sa) to sing it on. Lowercase re, ga, dha, ni are komal; an arrow means "
		"glide from one note to the next within the syllable.\n\n"
		f"{numbered}"
	)


# --- Step 3: ask Gemini to chant it ------------------------------------------

def synthesize(verse_text, style_prompt, voice=DEFAULT_VOICE, api_key=None):
	"""
	Ask Gemini's speech model to chant `verse_text` in the given style.

	Returns WAV bytes (24 kHz mono). `api_key` defaults to the GEMINI_API_KEY
	environment variable, which the SDK reads itself.
	"""
	from google import genai  # local-only dependency, imported on first use
	client = genai.Client(api_key=api_key) if api_key else genai.Client()
	interaction = client.interactions.create(
		model=GEMINI_TTS_MODEL,
		input=[{
			"type": "text",
			"text": verse_text,
			"annotations": [{"type": "speech_metadata", "style": style_prompt}],
		}],
		response_format={"type": "audio"},
		generation_config={"speech_config": [{"voice": voice}]},
	)
	if not interaction.output_audio or not interaction.output_audio.data:
		raise RuntimeError("Gemini returned no audio.")
	data = interaction.output_audio.data
	return base64.b64decode(data) if isinstance(data, str) else bytes(data)


# --- Putting it together -----------------------------------------------------

# SLP1 consonant letters (one letter per consonant, which makes regrouping simple).
SLP_CONSONANTS = set("kKgGNcCjJYwWqQRtTdDnpPbBmyrlvSzshL")


def close_syllables(syllables):
	"""
	Regroup Skrutable's open syllables (SLP1) the way they are usually read
	aloud: the first consonant of a cluster closes the syllable before it.

	["ku", "nde", "ndu"] → ["kun", "den", "du"]. Weights are unchanged: this
	only makes the prompt easier to read and pronounce.
	"""
	out = list(syllables)
	for i in range(1, len(out)):
		syl = out[i]
		if len(syl) >= 2 and syl[0] in SLP_CONSONANTS and syl[1] in SLP_CONSONANTS:
			out[i - 1] += syl[0]
			out[i] = syl[1:]
	return out


def scansion_lines(V, transliterator):
	"""
	(syllable_lines, weights_lines) from a Skrutable Verse.

	Syllables come out in IAST, regrouped by close_syllables, for the prompt;
	weights as "l"/"g" strings, one per line.
	"""
	weights_lines = [w for w in V.syllable_weights.split("\n") if w]
	syllable_lines = []
	for line in V.text_syllabified.split("\n"):
		if not line.strip():
			continue
		syllable_lines.append([
			transliterator.transliterate(syl, from_scheme="SLP", to_scheme="IAST")
			for syl in close_syllables(line.split())
		])
	return syllable_lines, weights_lines


def plan_recitation(V, audio_path, transliterator, reference_V=None):
	"""
	Steps 1 and 2: from the new verse's Skrutable result `V` and a model
	recording of the same meter, the style prompt and what went into it.

	`reference_V` is Skrutable's result for the recording's own text, if known.
	Without it, the recording is assumed to follow the new verse's scansion,
	which is exact for fixed-pattern meters and close for anuṣṭubh.
	"""
	syllable_lines, weights_lines = scansion_lines(V, transliterator)
	notes = []
	if reference_V is not None:
		_, ref_weights_lines = scansion_lines(reference_V, transliterator)
	else:
		ref_weights_lines = weights_lines
		notes.append("No text for the recording was given, so it was cut up using this verse's own scansion.")
	syllables, sa_hz, coverage, n_segments = hear_reference(
		audio_path, ref_weights_lines, reference_given=reference_V is not None,
	)
	notes.append(f"Took the recording to cover the {coverage}: {len(syllables)} syllables in {n_segments} sung stretches.")
	unvoiced = sum(1 for s in syllables if not s.svara)
	if unvoiced:
		notes.append(f"{unvoiced} syllable(s) had no clear pitch and were left without a svara.")
	prompt = build_style_prompt(syllable_lines, weights_lines, [s.svara for s in syllables])
	return RecitationPlan(
		style_prompt=prompt, sa_hz=sa_hz, reference_syllables=syllables,
		coverage=coverage, notes=notes,
	)


def recording_path(assets_dir, meter_label_hk, reciter):
	"""The model recording's file, named as the melody player names it."""
	slug = re.sub(r"\.", "", reciter).replace(" ", "-")
	return f"{assets_dir}/melodies/{meter_label_hk}-{slug}.mp3"
