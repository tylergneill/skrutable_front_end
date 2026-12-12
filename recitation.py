"""
AI recitation (local-only experiment): recite a verse in the style of a model recording.

The idea, in three steps:

1. **Hear the model recording.** Read the reciter's pitch and loudness from
   the small data file precomputed beside the recording (WORLD's Harvest
   tracker, via pyworld; see precompute_reference), find their pauses, and cut the recording into syllables using Skrutable's
   scansion of the same meter. Find the few notes the reciter actually uses
   (clusters of their pitch), take the one sung most as Sa, and give each
   syllable the sargam name of its note (Sa, Re, Ga …), or a glide ("Ga→Re")
   where it moves between notes. `sargam_alignment` writes this out under
   the recording's own syllables.
2. **Write a style prompt** for the new verse: its syllables, long or short
   from Skrutable's scansion, with the reciter's pauses, to be chanted on one
   level note.
3. **Ask Gemini's speech model** (gemini-3.8-flash-tts) to chant the new verse
   with that style prompt.
4. **Put the melody on.** Move each syllable of Gemini's level chant onto
   the reciter's svara for that position (WORLD vocoder, via pyworld),
   keeping Gemini's voice, pronunciation and timing. A shared meter is what
   makes this position-for-position mapping valid.

Steps 1 and 2 run fully locally and need no key; the prompt they produce can
also be pasted into Google AI Studio by hand. Step 3 needs a Gemini API key in
the GEMINI_API_KEY environment variable.

This module is only imported when the server is started with
`./launch.sh --recite` (see docs/recitation.md). Its extra libraries,
google-genai and pyworld (plus soundfile, only to analyse a recording that
has no data file yet), are deliberately NOT in requirements.in, so the
Docker images and the public site never carry them.

The model recordings are analysed ahead of time: `python recitation.py`
(or `make recitation-data`) writes <name>.pitch.json beside each MP3 in
assets/melodies, so the server never decodes or analyses audio for them.

Why Harvest and not Spotify's Basic Pitch (which Unbraid uses): a recitation
is a single voice, where a pitch tracker built for one voice is the better
fit, and it follows glides between notes. Harvest is also the tracker WORLD
uses to re-pitch Gemini's audio, so both sides are measured the same way.
Basic Pitch's Python package needs TensorFlow ≤ 2.15, which does not install
on Python 3.14.
"""

import base64
import sys
import warnings
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

# --- Tunable settings --------------------------------------------------------

# Pitch tracking (WORLD's Harvest, via pyworld). fmin/fmax cover low male
# to high female chanting voices. A model recording is analysed every 10 ms,
# Gemini's audio every 5 ms (the grid WORLD re-renders it on).
F0_MIN_HZ = 65.0
F0_MAX_HZ = 700.0
REFERENCE_FRAME_SECONDS = 0.010
WORLD_FRAME_SECONDS = 0.005
# Loudness is measured over windows this long, centred on each frame.
LOUDNESS_WINDOW_SECONDS = 0.046
# Precomputed analysis of a model recording sits beside it, as
# <name>.pitch.json (see precompute_reference); bump the version when the
# analysis changes, so stale files are recomputed rather than trusted.
REFERENCE_DATA_VERSION = 1
# Harvest calls even very quiet frames voiced (breath, room echo, the tail of
# a held note), which hides the pauses the cut relies on. In a model
# recording, a frame this many dB quieter than the median sung frame counts
# as silence. 15 dB lifted the twin-line score over 18 recordings from 0.72
# to 0.79 (25 dB: 0.76, 20 dB: 0.79, 12 dB: 0.77).
VOICING_GATE_DB = 15.0

# An unvoiced stretch at least this long is a pause (end of a pāda or a yati).
MIN_PAUSE_SECONDS = 0.2

# Relative length of a light (laghu) and heavy (guru) syllable, in beats.
# "h" (half a light syllable) is used only for the sargam recitation, where a
# light syllable sung on two notes becomes two note names.
BEATS = {"l": 1.0, "g": 2.0, "h": 0.5}

# A syllable just before a pause is stretched by this factor (chanters linger there).
PHRASE_FINAL_STRETCH = 1.5

# When the recording's own text is not given, the recording is assumed to cover
# the whole verse, its first half, or its first line, whichever implies a
# speaking rate closest to this (syllables per second of voiced chanting).
TYPICAL_SYLLABLES_PER_SECOND = 2.1

# A syllable "glides" when its start and end pitch differ by at least this many semitones.
# Finding the reciter's own notes: pitches are smoothed with a bell curve this
# wide (in cents), and a bump in the result counts as a note if it is at least
# this share of the biggest bump. Bumps closer than NOTE_MERGE_CENTS are one note.
NOTE_SMOOTHING_CENTS = 25
NOTE_MIN_SHARE = 0.08
NOTE_MERGE_CENTS = 90
# A pitch further than this from every note found is named by plain semitone.
NOTE_SNAP_CENTS = 150

# Sargam names for the twelve semitones above Sa. Lowercase = komal (flat);
# "Ma'" = tīvra (sharp) Ma. This is the common Hindustani convention.
SARGAM = ["Sa", "re", "Re", "ga", "Ga", "ma", "Ma'", "Pa", "dha", "Dha", "ni", "Ni"]

GEMINI_TTS_MODEL = "gemini-3.8-flash-tts"
DEFAULT_VOICE = "Fenrir"
# A few of Gemini's 30 prebuilt voices, offered in the UI in alphabetical
# order. Any of the 30 works.
VOICES = sorted(["Charon", "Kore", "Fenrir", "Aoede", "Orus", "Leda", "Puck", "Zephyr"])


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
	# The recording's whole pitch line (frame times in s, Hz with NaN where
	# unsung), so correct_pitch can copy the reciter's actual curve.
	reference_times: np.ndarray | None = None
	reference_f0: np.ndarray | None = None
	# Indices of the reference syllables that a pause follows.
	reference_pauses: list[int] = field(default_factory=list)


# --- Step 1: hear the model recording ----------------------------------------

@dataclass
class Track:
	"""
	What the cutting and pitch steps need to know of a recording, one value
	per frame: frame times (s), pitch (Hz, NaN where nothing is sung), and
	loudness (dB below the loudest frame).
	"""
	times: np.ndarray
	f0: np.ndarray
	db: np.ndarray


def loudness_db(x, fs, times):
	"""RMS loudness in dB (0 = loudest frame) of `x` around each frame time."""
	win = max(1, int(round(fs * LOUDNESS_WINDOW_SECONDS)))
	sq = np.concatenate([[0.0], np.cumsum(x.astype(np.float64) ** 2)])
	centre = np.round(times * fs).astype(int)
	lo = np.clip(centre - win // 2, 0, len(x))
	hi = np.clip(centre + win // 2, 0, len(x))
	rms = np.sqrt((sq[hi] - sq[lo]) / np.maximum(hi - lo, 1))
	return 20 * np.log10(np.maximum(rms, 1e-6) / max(float(rms.max()), 1e-6))


def analyse_audio(x, fs, frame_seconds=REFERENCE_FRAME_SECONDS):
	"""
	Pitch (WORLD's Harvest) and loudness of mono audio `x` at rate `fs`.
	Returns a Track, plus Harvest's own f0 (0 where unvoiced) for re-rendering.
	"""
	import pyworld  # local-only dependency, imported on first use
	f0, times = pyworld.harvest(
		np.ascontiguousarray(x, dtype=np.float64), fs,
		f0_floor=F0_MIN_HZ, f0_ceil=F0_MAX_HZ, frame_period=frame_seconds * 1000,
	)
	track = Track(times=times, f0=np.where(f0 > 0, f0, np.nan), db=loudness_db(x, fs, times))
	return track, f0


def read_audio(audio_path):
	"""Decode an audio file (MP3, WAV, FLAC …) to mono float samples: (x, fs)."""
	import soundfile as sf  # needed only to analyse a recording afresh
	x, fs = sf.read(audio_path, dtype="float64", always_2d=True)
	return x.mean(axis=1), fs


def reference_data_path(audio_path):
	"""Where a model recording's precomputed analysis is kept."""
	return re.sub(r"\.[^./]+$", "", audio_path) + ".pitch.json"


def precompute_reference(audio_path):
	"""
	Analyse a model recording once and save the result beside it as light
	data (<name>.pitch.json, a few dozen KB): pitch to 0.1 Hz and loudness to
	1 dB every 10 ms. The server then never decodes or analyses the MP3.
	Returns the path written.
	"""
	import json
	x, fs = read_audio(audio_path)
	track, _ = analyse_audio(x, fs)
	data = {
		"version": REFERENCE_DATA_VERSION,
		"frame_seconds": REFERENCE_FRAME_SECONDS,
		"f0_tenths_hz": [0 if not np.isfinite(v) else int(round(v * 10)) for v in track.f0],
		"loudness_db": [int(round(v)) for v in track.db],
	}
	out = reference_data_path(audio_path)
	with open(out, "w", encoding="utf-8") as f:
		json.dump(data, f, separators=(",", ":"))
	return out


def gate_quiet_frames(track, gate_db=VOICING_GATE_DB):
	"""
	Mark as unsung the frames more than `gate_db` below the median loudness
	of the sung ones (see VOICING_GATE_DB). Applied when a model recording is
	loaded, not when it is precomputed, so the gate can change without
	recomputing the data files.
	"""
	sung = np.isfinite(track.f0)
	if not sung.any():
		return track
	f0 = track.f0.copy()
	f0[track.db < np.median(track.db[sung]) - gate_db] = np.nan
	return Track(times=track.times, f0=f0, db=track.db)


def reference_track(audio_path):
	"""
	The Track of a model recording, quiet frames gated (gate_quiet_frames):
	from its precomputed file if there is a current one, otherwise analysed
	now (an uploaded file, say).
	"""
	import json
	import os
	path = reference_data_path(audio_path)
	if os.path.exists(path):
		with open(path, encoding="utf-8") as f:
			data = json.load(f)
		if data.get("version") == REFERENCE_DATA_VERSION:
			f0 = np.array(data["f0_tenths_hz"], dtype=np.float64) / 10
			db = np.array(data["loudness_db"], dtype=np.float64)
			times = np.arange(len(f0)) * data["frame_seconds"]
			return gate_quiet_frames(Track(times=times, f0=np.where(f0 > 0, f0, np.nan), db=db))
	x, fs = read_audio(audio_path)
	return gate_quiet_frames(analyse_audio(x, fs)[0])


def _frames(seconds, times):
	"""How many frames of `times` make up `seconds` (at least 1)."""
	step = float(times[1] - times[0]) if len(times) > 1 else REFERENCE_FRAME_SECONDS
	return max(1, int(round(seconds / step)))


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
	otherwise all are placed across the whole text (place_pauses). Where all
	lines share one pattern, they vote on where the in-line pauses go. Then each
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
		within = [
			place_pauses(seconds[li * per_line:(li + 1) * per_line], line)
			for li, line in enumerate(weights_lines)
		]
		if len(set(weights_lines)) == 1:
			# Every line has the same pattern, so its pauses (the yati) fall in
			# the same places: let the lines vote, which fixes one line whose
			# tempo misled the placement.
			agreed = [Counter(slot).most_common(1)[0][0] for slot in zip(*within)]
			within = [agreed] * n_lines
		pause_after = []
		offset = 0
		for li, line in enumerate(weights_lines):
			pause_after += [offset + i for i in within[li]]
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


def boundary_candidates(track):
	"""
	Places in a recording where one syllable may end and the next begin.

	Three kinds, each with a strength used when choosing among them:
	pauses (silence between sung stretches), unvoiced runs inside a stretch
	(most consonants), and dips in loudness (consonants sung through, like
	nasals), plus a weak fallback grid every 50 ms. Returns (prev_end, next_start, strength, is_pause) tuples in time
	order, where prev_end < next_start only across a gap.
	"""
	times, f0, db = track.times, track.f0, track.db
	n = min(len(db), len(times))
	db, t, voiced = db[:n], times[:n], ~np.isnan(f0[:n])
	k = _frames(0.029, t)  # about 60 ms of smoothing
	smooth = np.convolve(np.pad(db, k, mode="edge"), np.ones(2 * k + 1) / (2 * k + 1), mode="same")[k:-k]

	candidates = []
	# Unvoiced runs: long ones are pauses, short ones consonants.
	i = 0
	while i < n:
		if voiced[i]:
			i += 1
			continue
		j = i
		while j < n and not voiced[j]:
			j += 1
		if 0 < i and j < n:  # skip leading and trailing silence
			gap = t[j] - t[i]
			if gap >= MIN_PAUSE_SECONDS:
				candidates.append((float(t[i]), float(t[j]), 3.0, True))
			else:
				mid = float((t[i] + t[j - 1]) / 2)
				candidates.append((mid, mid, 1.5, False))
		i = j
	# Loudness dips inside voiced sound.
	around = _frames(0.08, t)
	for k in range(1, n - 1):
		if voiced[k] and smooth[k] < smooth[k - 1] and smooth[k] <= smooth[k + 1]:
			lo, hi = max(0, k - around), min(n, k + around + 1)
			depth = min(smooth[lo:k].max(), smooth[k + 1:hi].max()) - smooth[k]
			if depth >= 1.0:
				candidates.append((float(t[k]), float(t[k]), min(depth / 6.0, 1.0), False))
	# A fallback grid, so a syllable edge can fall anywhere if it must.
	have = {round(c[0], 2) for c in candidates}
	for k in range(0, n, _frames(0.05, t)):
		if voiced[k] and round(float(t[k]), 2) not in have:
			candidates.append((float(t[k]), float(t[k]), 0.0, False))
	candidates.sort()
	return candidates


def cut_by_syllables(track, weights_lines, line_end_bonus=0.0, free=(), with_cost=False):
	"""
	Give each syllable a time span by finding where syllables meet in the
	audio itself, for a voice whose pauses can't be trusted (a speech model's).

	cut_into_syllables relies on the pauses falling where the reciter's do
	and shares out the time between them by beats; one stray pause or breath
	then puts every later note on the wrong syllable. Here every possible
	syllable edge is listed (boundary_candidates) and dynamic programming
	picks exactly one fewer than there are syllables, trading off strong
	edges against syllable lengths that fit their beats at one steady tempo.
	A pause is just a strong edge, so pauses anywhere are fine.

	`line_end_bonus` adds to a pause's strength where it falls at a line end,
	for a reciter, who breathes at line ends far more often than elsewhere.
	`free` holds the indices of syllables that may be either long or short
	(see free_syllables); each is given whichever length fits the audio
	better, with a small cost (FREE_WEIGHT_COST) for differing from
	`weights_lines`.

	Returns (spans, pause_after) like cut_into_syllables, and the cut's total
	cost as a third item if `with_cost`.
	"""
	weights = "".join(weights_lines)
	n_syl = len(weights)
	line_ends = set(np.cumsum([len(w) for w in weights_lines]) - 1)
	beats = [BEATS[w] * (PHRASE_FINAL_STRETCH if i in line_ends else 1.0) for i, w in enumerate(weights)]
	# The other length, for syllables whose length isn't fixed.
	other = {
		i: BEATS["g" if weights[i] == "l" else "l"] * (PHRASE_FINAL_STRETCH if i in line_ends else 1.0)
		for i in free
	}
	segments = find_sung_segments(track.times, track.f0)
	if not segments:
		raise ValueError("No chanting found in the audio.")
	start, end = segments[0][0], segments[-1][1]
	cands = [c for c in boundary_candidates(track) if start < c[0] and c[1] < end]
	sung = sum(e - b for b, e in segments)
	tempo = sung / sum(beats)  # seconds per beat

	# Points: 0 is the start, 1..M the candidates, M+1 the end.
	ends = [start] + [c[0] for c in cands] + [end]
	starts = [start] + [c[1] for c in cands] + [end]
	strength = [0.0] + [c[2] for c in cands] + [0.0]
	is_pause = np.array([False] + [c[3] for c in cands] + [False])
	n_pts = len(ends)
	EDGE_WEIGHT = 1.0
	INF = float("inf")
	cost = np.full((n_syl + 1, n_pts), INF)
	back = np.zeros((n_syl + 1, n_pts), dtype=int)
	cost[0, 0] = 0.0
	ends_arr = np.array(ends)
	for k in range(1, n_syl + 1):
		want = tempo * beats[k - 1]
		alt = tempo * other[k - 1] if (k - 1) in other else None
		lo_d = 0.25 * min(want, alt or want)
		hi_d = 4.0 * max(want, alt or want)
		# a pause here ends line k's syllable: preferred at line ends
		bonus = line_end_bonus if (k - 1) in line_ends and k < n_syl else 0.0
		prev = np.nonzero(np.isfinite(cost[k - 1]))[0]
		for b in range(1, n_pts):
			if k < n_syl and b == n_pts - 1:
				continue  # only the last syllable may end at the end
			if k == n_syl and b != n_pts - 1:
				continue
			# syllable k runs from point a's next_start to point b's prev_end
			durations = ends_arr[b] - np.array([starts[a] for a in prev])
			ok = (durations >= lo_d) & (durations <= hi_d) & (prev < b)
			if not ok.any():
				continue
			fit = ((durations[ok] - want) / (0.35 * want)) ** 2
			if alt is not None:
				fit = np.minimum(fit, ((durations[ok] - alt) / (0.35 * alt)) ** 2 + FREE_WEIGHT_COST)
			c = cost[k - 1, prev[ok]] + fit - EDGE_WEIGHT * strength[b] - bonus * is_pause[b]
			best = int(np.argmin(c))
			cost[k, b] = c[best]
			back[k, b] = prev[ok][best]
	if not np.isfinite(cost[n_syl, n_pts - 1]):
		raise ValueError("Could not match the audio's syllables to the verse.")
	chosen = [n_pts - 1]
	for k in range(n_syl, 0, -1):
		chosen.append(back[k, chosen[-1]])
	chosen.reverse()  # point indices: start, n_syl-1 boundaries, end
	spans = [(starts[chosen[k]], ends[chosen[k + 1]]) for k in range(n_syl)]
	pause_after = [k for k in range(n_syl - 1) if cands[chosen[k + 1] - 1][3]]
	if with_cost:
		return spans, pause_after, float(cost[n_syl, n_pts - 1])
	return spans, pause_after


# Cost, in the units of cut_by_syllables, of hearing a free syllable with the
# other length than the new verse has there.
FREE_WEIGHT_COST = 0.3
# Extra strength of a reciter's pause that falls at a line end.
LINE_END_PAUSE_BONUS = 2.0


def free_syllables(weights_lines, meter_label=""):
	"""
	Syllables of the model recording whose length may differ from the new
	verse's, since the recording sings other words: every line's last
	syllable (anceps in all meters); in anuṣṭubh all but the fifth to seventh
	of each pāda; in upajāti each line's first (indravajrā and upendravajrā
	lines mixed). Returns a set of syllable indices over the whole verse.
	"""
	lens = [len(w) for w in weights_lines]
	starts = np.cumsum([0] + lens)
	free = {int(starts[i + 1] - 1) for i in range(len(lens))}
	label = meter_label.lower()
	if label.startswith("anuṣṭubh") or (lens and all(n == 8 for n in lens)):
		for i in range(len(lens)):
			free |= {int(starts[i] + j) for j in range(lens[i]) if j not in (4, 5, 6)}
	if label.startswith("upajāti"):
		free |= {int(starts[i]) for i in range(len(lens))}
	return free


def lines_agreement(times, f0, spans, weights_lines):
	"""
	How well a cut of a model recording lets its lines' tunes match.

	Chanted verse repeats its tune line by line (all lines alike, or odd and
	even lines alike), so when each syllable is cut in the right place, each
	line's run of syllable pitches matches its twin's. For every line, the
	best correlation (of per-syllable median pitch) with another line of the
	same length is taken; the mean over lines is returned, -1 to 1, or NaN
	if nothing could be compared. Needs no knowledge of the recording's text.
	"""
	pitches = []
	for start, end in spans:
		p = _median_pitch(times, f0, start, end)
		pitches.append(math.log2(p) if p else np.nan)
	lines, i = [], 0
	for w in weights_lines:
		lines.append(np.array(pitches[i:i + len(w)]))
		i += len(w)
	best = []
	for i, a in enumerate(lines):
		scores = []
		for j, b in enumerate(lines):
			if j == i or len(b) != len(a):
				continue
			ok = np.isfinite(a) & np.isfinite(b)
			if ok.sum() >= 4 and np.std(a[ok]) > 0 and np.std(b[ok]) > 0:
				scores.append(float(np.corrcoef(a[ok], b[ok])[0, 1]))
		if scores:
			best.append(max(scores))
	return float(np.mean(best)) if best else float("nan")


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


def find_scale(times, f0, spans):
	"""
	The few notes the reciter actually uses, in Hz, lowest first, with how
	much each is sung.

	A chanting voice wanders up to half a semitone around each note and slides
	between notes, so naming every pitch by its nearest semitone splits one
	sung note into two names. Instead, every voiced frame inside the syllables
	is pooled, smoothed into a curve, and each bump of the curve is one note.
	"""
	cents = []
	for start, end in spans:
		mask = (times >= start) & (times < end) & np.isfinite(f0)
		cents.extend(1200 * np.log2(f0[mask] / 440.0))
	if not cents:
		raise ValueError("No sung pitch found in the recording.")
	cents = np.array(cents)
	grid = np.arange(cents.min() - 100, cents.max() + 100, 5.0)
	density = np.zeros_like(grid)
	for chunk in np.array_split(cents, max(1, len(cents) // 2000)):  # keeps memory small
		density += np.exp(-0.5 * ((grid[:, None] - chunk[None, :]) / NOTE_SMOOTHING_CENTS) ** 2).sum(axis=1)
	peaks = [
		i for i in range(1, len(grid) - 1)
		if density[i] >= density[i - 1] and density[i] > density[i + 1]
		and density[i] >= NOTE_MIN_SHARE * density.max()
	]
	notes = []  # [cents, weight]
	for i in peaks:
		if notes and grid[i] - notes[-1][0] < NOTE_MERGE_CENTS:
			# two bumps this close are one note sung loosely: keep the taller one's place
			if density[i] > notes[-1][1]:
				notes[-1] = [grid[i], density[i]]
			continue
		notes.append([grid[i], density[i]])
	return [(440.0 * 2 ** (c / 1200), float(w)) for c, w in notes]


def choose_sa(scale, sa_hz=None):
	"""
	Which of the reciter's notes is Sa.

	Unless `sa_hz` is given, the note sung the most is taken as Sa: a chant
	keeps coming back to its home note. If that is wrong, every name shifts by
	the same interval and the shape of the melody stays right, so a known Sa
	can be passed in to fix the names.
	"""
	if sa_hz:
		return float(sa_hz)
	return max(scale, key=lambda note: note[1])[0]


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


def snap_to_scale(hz, scale):
	"""The reciter's note nearest to `hz`, or `hz` itself if none is close."""
	nearest = min((note for note, _ in scale), key=lambda note: abs(math.log2(hz / note)))
	return nearest if abs(1200 * math.log2(hz / nearest)) <= NOTE_SNAP_CENTS else hz


def name_svaras(syllables, sa_hz, scale):
	"""
	Fill in each syllable's svara: one name, or "A→B" where its first and
	second halves sit on different notes of the reciter's scale.
	"""
	for s in syllables:
		if not (s.pitch_start or s.pitch_end):
			s.svara = ""
			continue
		a = sargam_name(snap_to_scale(s.pitch_start or s.pitch_end, scale), sa_hz)
		b = sargam_name(snap_to_scale(s.pitch_end or s.pitch_start, scale), sa_hz)
		s.svara = a if a == b else f"{a}→{b}"


def choose_coverage(segments, weights_lines, reference_given):
	"""
	Decide how much of the verse the model recording covers.

	With the recording's own text given, it covers exactly that text. Without
	it, guess between the whole verse, its first half and its first line, by
	which one implies a chanting rate closest to TYPICAL_SYLLABLES_PER_SECOND.

	Returns (label, the covered lines' weights strings).
	"""
	if reference_given:
		return "text given for it", weights_lines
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


def hear_reference(audio_path, weights_lines, reference_given=False, sa_hz=None, meter_label=""):
	"""
	Step 1 end to end: syllable-by-syllable svaras of a model recording.

	`weights_lines` is the scansion ("l"/"g" per syllable, one string per line)
	of the recording's own text if known, otherwise of the new verse, which in
	a fixed-pattern meter is the same thing. `sa_hz` overrides the guessed Sa.
	`meter_label` (Skrutable's) says which syllables may differ in length
	when the recording's own text isn't known (free_syllables).

	Two cuts are made, and the one whose lines' tunes agree best is kept
	(lines_agreement): one shares the time between pauses out by beats
	(cut_into_syllables), the other finds syllable edges in the audio
	(cut_by_syllables), preferring pauses at line ends. Neither wins on every
	recording, and the check needs no knowledge of the recording's text.

	Returns (syllables, sa_hz, coverage label, number of sung stretches,
	indices of the syllables a pause follows, (times, f0) pitch track,
	a note on which cut was kept).
	"""
	track = reference_track(audio_path)
	times, f0 = track.times, track.f0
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
	by_beats = cut_into_syllables(segments, covered_lines)
	free = set() if reference_given else free_syllables(covered_lines, meter_label)
	try:
		by_edges = cut_by_syllables(
			track, covered_lines,
			line_end_bonus=LINE_END_PAUSE_BONUS, free=free,
		)
	except ValueError:
		by_edges = None
	score_beats = lines_agreement(times, f0, by_beats[0], covered_lines)
	score_edges = lines_agreement(times, f0, by_edges[0], covered_lines) if by_edges else float("nan")
	# keep the beats cut unless the edges cut clearly agrees better (NaN never wins)
	if by_edges and score_edges > score_beats + 0.02:
		(spans, pause_after), kept = by_edges, "at its own syllable edges"
	else:
		(spans, pause_after), kept = by_beats, "by sharing time out between its pauses"
	cut_note = (
		f"Cut the recording {kept} (its lines' tunes agree {max(score_beats, score_edges if by_edges else -1):.2f}; "
		f"by pauses {score_beats:.2f}, by edges {score_edges:.2f})."
	)
	syllables = measure_syllables(times, f0, spans)
	scale = find_scale(times, f0, spans)
	sa_hz = choose_sa(scale, sa_hz)
	name_svaras(syllables, sa_hz, scale)
	return syllables, sa_hz, coverage, len(segments), pause_after, (times, f0), cut_note


# --- Step 2: write the style prompt ------------------------------------------

def build_style_prompt(syllable_lines, weights_lines, yati=()):
	"""
	Write the style instruction for Gemini.

	`syllable_lines` and `weights_lines` describe the NEW verse (from
	Skrutable's scansion); `yati` lists the in-line pauses the reciter makes,
	as the number of syllables before each.

	Gemini follows rhythm and manner well but not named notes, so it is asked
	to chant on one level note, and the melody is put on afterwards by
	correct_pitch. A level voice is also easier to cut into syllables. The
	wording follows a prompt that worked well in AI Studio: the manner, the
	long/short rule, the pauses, then each line written out. This function is
	the one place to change it.
	"""
	stops = set(yati)
	lines_out = []
	for syls, weights in zip(syllable_lines, weights_lines):
		parts = []
		for k, (syl, w) in enumerate(zip(syls, weights), start=1):
			parts.append(f"{syl} ({'long' if w == 'g' else 'short'})")
			if k in stops and k < len(syls):
				parts.append("(breath)")
		lines_out.append(" · ".join(parts))
	numbered = "\n".join(f"Line {i + 1}: {line}" for i, line in enumerate(lines_out))
	rhythm = ""
	if len(set(weights_lines)) == 1:
		beats = []
		for k, w in enumerate(weights_lines[0], start=1):
			beats.append("DUM" if w == "g" else "da")
			if k in stops and k < len(weights_lines[0]):
				beats.append("—")
		rhythm = f"Every line has the same rhythm: {' '.join(beats)}\n\n"
	breath = (
		f"Take a short breath after syllable {', '.join(str(n) for n in sorted(stops))} of each line, and pause "
		if stops else "Pause "
	)
	return (
		"Chant this Sanskrit verse slowly and steadily, like a pandit reciting a stotra, "
		"but entirely on one single steady note: keep the pitch level from the first syllable "
		"to the last, with no melody, no rise and fall, and no vibrato. "
		"A long syllable gets two beats, a short syllable gets one. Keep the beat even and never "
		"rush the short syllables. "
		f"{breath}at the end of each line, longer at the end of each half-verse.\n\n"
		f"{rhythm}"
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
		# The SDK sends this to v1, where the TTS models are not listed;
		# they answer only on v1beta.
		api_version="v1beta",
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


# --- Step 4: pitch-correct the speech model's audio -------------------------

# How quickly the corrected pitch moves from one syllable's note to the next.
NOTE_TRANSITION_SECONDS = 0.04
# Share of the voice's own wobble around its note that is kept (0 = flat tones).
KEEP_WOBBLE = 0.5


def _reference_curve(plan):
	"""
	The reciter's pitch line, cleaned for copying: (times, Hz), or (None, None)
	if the plan has no track. Single-frame octave slips are removed with a
	short median, and short gaps (a consonant) are bridged so a syllable's
	curve has no holes; longer silences stay NaN.
	"""
	if plan.reference_f0 is None:
		return None, None
	times, f0 = plan.reference_times, plan.reference_f0
	log_f = np.log(f0)  # NaN stays NaN
	# Octave slips: chant stays within about an octave around its middle,
	# but the pitch tracker sometimes hears a breathy or creaky end of
	# phrase an octave down (or up). Fold any frame more than 900 cents from
	# the recording's median pitch back by an octave.
	off = log_f - np.nanmedian(log_f)
	octave = np.log(2)
	fold = np.isfinite(off) & (np.abs(off) > np.log(2 ** (900 / 1200)))
	log_f[fold] -= np.round(off[fold] / octave) * octave
	k = _frames(0.029, times)  # median over about 60 ms
	padded = np.pad(log_f, k, mode="edge")
	windows = np.lib.stride_tricks.sliding_window_view(padded, 2 * k + 1)
	with warnings.catch_warnings():
		warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN windows
		smooth = np.nanmedian(windows, axis=1)
	smooth[~np.isfinite(log_f)] = np.nan
	ok = np.isfinite(smooth)
	if ok.sum() < 2:
		return None, None
	filled = np.interp(times, times[ok], smooth[ok])
	# leave long gaps (pauses) unfilled
	gap_frames = _frames(MIN_PAUSE_SECONDS, times)
	run = 0
	for i in range(len(ok) + 1):
		if i < len(ok) and not ok[i]:
			run += 1
			continue
		if run > gap_frames:
			filled[i - run:i] = np.nan
		run = 0
	return times, np.exp(filled)


def read_wav_bytes(wav_bytes):
	"""A 16-bit PCM WAV (as Gemini returns) to mono float samples: (x, fs)."""
	import io
	import wave
	with wave.open(io.BytesIO(wav_bytes)) as w:
		if w.getsampwidth() != 2:
			raise ValueError(f"Expected 16-bit audio, got {8 * w.getsampwidth()}-bit.")
		fs, channels = w.getframerate(), w.getnchannels()
		pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
	x = pcm.reshape(-1, channels).mean(axis=1) / 32768.0
	return x, fs


def write_wav_bytes(x, fs):
	"""Mono float samples (-1..1) to a 16-bit PCM WAV."""
	import io
	import wave
	pcm = (np.clip(x, -1, 1) * 32767).astype("<i2")
	buf = io.BytesIO()
	with wave.open(buf, "wb") as w:
		w.setnchannels(1)
		w.setsampwidth(2)
		w.setframerate(fs)
		w.writeframes(pcm.tobytes())
	return buf.getvalue()


def _finish_pitch_line(target, f0, wobble):
	"""
	Turn a target pitch line (Hz per WORLD frame, NaN where nothing was set)
	into the f0 that WORLD synthesizes: frames with no target keep the voice's
	own pitch, gaps are bridged, steps between notes are smoothed, `wobble`
	(0..1) of the voice's own wobble around its note is kept, and unvoiced
	frames stay at 0. `f0` is the voice's own pitch on the same frames.
	`target` is filled in place where it had no pitch (the caller's check
	reads it afterwards).
	"""
	# Syllables without a note keep the speaker's pitch, moved like the rest.
	missing = np.isnan(target) & (f0 > 0)
	target[missing] = f0[missing]
	# Bridge the frames that still have no pitch (silence, unvoiced
	# consonants) from their neighbours before smoothing. Left at zero, they
	# would drag the smoothed line down at the edge of every sung stretch,
	# a growl down toward 10 Hz as each phrase starts and ends.
	known = np.isfinite(target) & (target > 0)
	if not known.any():
		raise ValueError("No pitch to put on the recited audio.")
	log_t = np.interp(np.arange(len(target)), np.flatnonzero(known), np.log(target[known]))
	# Smooth the steps between notes.
	width = max(1, int(NOTE_TRANSITION_SECONDS / 0.005))
	log_t = np.convolve(np.pad(log_t, width, mode="edge"), np.ones(2 * width + 1) / (2 * width + 1), mode="same")[width:-width]
	# Keep some of the voice's own wobble around its note.
	voiced = f0 > 0
	own = np.log(np.maximum(f0, 1.0))
	own_smooth = np.convolve(np.pad(own, 20, mode="edge"), np.ones(41) / 41, mode="same")[20:-20]
	return np.where(voiced, np.exp(log_t + wobble * (own - own_smooth)), 0.0)


def correct_pitch(wav_bytes, weights_lines, plan, detail=None):
	"""
	Move each syllable of a recited WAV onto the reciter's svara for it.

	A speech model follows rhythm and manner well but not named notes, so its
	own timing and voice are kept and only the pitch is replaced: the WAV is
	cut into the new verse's syllables at its own consonant and loudness
	edges (cut_by_syllables, since its pauses can fall anywhere), and the WORLD vocoder re-renders it with
	each syllable's pitch set to the reference melody's note for that
	position (a glide where the reference glides). The melody is moved as a
	whole into the speaker's own register, so a low voice stays low.

	Needs pyworld (local-only). Returns (WAV bytes, notes). If `detail` is a
	dict, the syllable cut and the pitch before and after are put in it (keys
	spans, before, after: lists and Tracks) for pitch_graph.
	"""
	import pyworld

	x, fs = read_wav_bytes(wav_bytes)

	# WORLD analysis on its 5 ms grid; the same pitch line serves for finding
	# the syllables and, later, as the voice's own pitch.
	track, f0 = analyse_audio(x, fs, WORLD_FRAME_SECONDS)
	t = track.times
	times, f0_track = track.times, track.f0
	segments = find_sung_segments(times, f0_track)
	if not segments:
		raise ValueError("Could not find any singing in the recited audio.")
	# Gemini pauses where it likes, not only at line ends, so its syllables
	# are found from the audio's own edges (consonants, loudness dips) rather
	# than shared out by pauses and beats as for a model recording.
	spans, pause_after = cut_by_syllables(track, weights_lines)
	# What the voice actually did, for judging the cut: stretch lengths and
	# where the pauses were taken (syllable counts within each line).
	line_starts = np.cumsum([0] + [len(w) for w in weights_lines])
	def at(i):
		line = int(np.searchsorted(line_starts, i, side="right")) - 1
		return f"{line + 1}.{i - line_starts[line] + 1}"
	timing = (
		f"Gemini's audio: {len(segments)} sung stretches "
		f"({', '.join(f'{e - b:.1f}' for b, e in segments)} s), pauses read after line.syllable "
		f"{', '.join(at(i) for i in pause_after) or 'none'}."
	)

	# The target notes, reference svaras reused position by position, moved
	# so that the melody's middle sits at the speaker's middle.
	ref = plan.reference_syllables
	ref_pitches = [p for r in ref for p in (r.pitch_start, r.pitch_end) if p]
	speaker = f0_track[np.isfinite(f0_track)]
	shift = float(np.median(speaker)) / float(np.median(ref_pitches))
	sa_out = plan.sa_hz * shift

	def target_hz(name):
		octave = 0
		if name.startswith("low "):
			octave, name = -1, name[4:]
		elif name.startswith("high "):
			octave, name = 1, name[5:]
		return sa_out * 2 ** ((SARGAM.index(name) + 12 * octave) / 12)

	# Spectral envelope and aperiodicity, then a new pitch line on the same grid.
	sp = pyworld.cheaptrick(x, f0, t, fs)
	ap = pyworld.d4c(x, f0, t, fs)
	target = np.full_like(f0, np.nan)
	ref_t, ref_curve = _reference_curve(plan)
	for k, (start, end) in enumerate(spans):
		r = ref[k % len(ref)]
		inside = (t >= start) & (t < end)
		if ref_curve is not None:
			# The reciter's own pitch line over this syllable, stretched to the
			# syllable's length here and moved into the speaker's register:
			# slides, turns and scoops come along, not just the notes.
			u = r.start + (t[inside] - start) / max(end - start, 1e-3) * (r.end - r.start)
			sung = np.interp(u, ref_t, ref_curve, left=np.nan, right=np.nan)
			if np.isfinite(sung).any():
				target[inside] = shift * sung
				continue
		if not r.svara:
			continue
		parts = r.svara.split("→")
		a, b = target_hz(parts[0]), target_hz(parts[-1])
		mid = (start + end) / 2
		# hold the first note for the first half, then glide to the second
		frac = np.clip((t[inside] - mid) / max(end - mid, 1e-3), 0, 1)
		target[inside] = a * (b / a) ** frac
	new_f0 = _finish_pitch_line(target, f0, wobble=0.0 if ref_curve is not None else KEEP_WOBBLE)

	out = pyworld.synthesize(new_f0, sp, ap, fs, frame_period=WORLD_FRAME_SECONDS * 1000)
	out = out / max(1e-9, np.abs(out).max()) * 0.9
	wav_out = write_wav_bytes(out, fs)

	# Check: did each syllable actually land on its note? Measured from the
	# output itself and printed to the server's terminal (not the page).
	out_track, _ = analyse_audio(out, fs, WORLD_FRAME_SECONDS)
	t_out, f0_out = out_track.times, out_track.f0
	report, misses = [], 0
	for k, (start, end) in enumerate(spans):
		svara = ref[k % len(ref)].svara
		inside = (t_out >= start) & (t_out < end) & np.isfinite(f0_out)
		before = (times >= start) & (times < end) & np.isfinite(f0_track)
		if not inside.any():
			report.append(f"{at(k)} {svara or '-'}: no pitch")
			continue
		in_t = (t >= start) & (t < end) & np.isfinite(target)
		want = float(np.median(target[in_t])) if in_t.any() else target_hz(svara.split("→")[0])
		got = float(np.median(f0_out[inside]))
		was = float(np.median(f0_track[before])) if before.any() else float("nan")
		off = 1200 * math.log2(got / want)
		misses += abs(off) > 100
		report.append(f"{at(k)} {svara}: {start:5.2f}-{end:5.2f}s  Gemini {was:5.0f} Hz  wanted {want:5.0f}  got {got:5.0f} ({off:+.0f} cents)")
	print("\n[recite] " + timing, file=sys.stderr)
	print(f"[recite] {len(spans) - misses} of {len(spans)} syllables within 100 cents of the reciter's (median) pitch", file=sys.stderr)
	print("\n".join("[recite]   " + r for r in report), file=sys.stderr)

	if detail is not None:
		detail.update(spans=spans, before=track, after=out_track)
	notes = [timing, f"Pitch-corrected onto the reciter's melody, moved to the voice's register (Sa about {sa_out:.0f} Hz)."]
	return wav_out, notes


# --- Reciting the sargam itself ---------------------------------------------
#
# The same pipeline, with the note names as the text: Gemini chants "sā re ga
# …" on one level note, one name per note the reciter sings, and each name is
# then given the reciter's pitch over that note. Unlike a verse, where Gemini's
# own timing is kept, each name is also stretched or squeezed to that note's
# length in the recording (at Gemini's overall pace), since a syllable sung on
# two notes is split into two names whose lengths only the recording knows.

# How each sargam name is said: Devanagari for Gemini, romanized for the prompt.
SPOKEN_DEV = {"Sa": "सा", "re": "रे", "Re": "रे", "ga": "ग", "Ga": "ग", "ma": "म", "Ma'": "म",
              "Pa": "प", "dha": "ध", "Dha": "ध", "ni": "नि", "Ni": "नि"}
SPOKEN_ROMAN = {"Sa": "sā", "re": "re", "Re": "re", "ga": "ga", "Ga": "ga", "ma": "ma", "Ma'": "ma",
                "Pa": "pa", "dha": "dha", "Dha": "dha", "ni": "ni", "Ni": "ni"}
# Neither part of a syllable split into two notes is given less than this
# share of it, so a quick scoop at either edge doesn't make a note of its own.
MIN_NOTE_SHARE = 0.2


@dataclass
class SargamNote:
	"""One note name of the sargam recitation."""
	name: str  # as in SyllableSvara.svara, one note: "Ga", "low Pa"
	weight: str  # "g", "l" or "h", for its beats (BEATS)
	ref_start: float  # where the note is sung in the recording, seconds
	ref_end: float
	breath_after: bool = False  # the reciter pauses after it


def svara_hz(name, sa_hz):
	"""Frequency of a note name ("Ga", "low Pa", "high Sa") for a given Sa."""
	octave = 0
	if name.startswith("low "):
		octave, name = -1, name[4:]
	elif name.startswith("high "):
		octave, name = 1, name[5:]
	return sa_hz * 2 ** ((SARGAM.index(name) + 12 * octave) / 12)


def _turn_time(ref_t, ref_curve, syllable, a_hz, b_hz):
	"""
	Where, inside a reference syllable sung on two notes, the voice moves
	from the first (`a_hz`) to the second (`b_hz`): the moment that best
	splits its frames into "nearer a" before and "nearer b" after. Falls back
	to the middle of the syllable without enough pitch to go on.
	"""
	start, end = syllable.start, syllable.end
	mid = (start + end) / 2
	if ref_curve is None:
		return mid
	inside = (ref_t >= start) & (ref_t < end) & np.isfinite(ref_curve)
	if inside.sum() < 4:
		return mid
	t, lc = ref_t[inside], np.log(ref_curve[inside])
	nearer_b = (lc - (math.log(a_hz) + math.log(b_hz)) / 2) * np.sign(math.log(b_hz / a_hz)) > 0
	# mismatches if the turn is before frame i: b-frames before it, a-frames from it on
	wrong = np.concatenate([[0], np.cumsum(nearer_b)]) + np.concatenate([np.cumsum(~nearer_b[::-1])[::-1], [0]])
	lo = int(np.ceil(MIN_NOTE_SHARE * len(t)))
	hi = int(np.floor((1 - MIN_NOTE_SHARE) * len(t)))
	if hi <= lo:
		return mid
	i = lo + int(np.argmin(wrong[lo:hi + 1]))
	return float(t[min(i, len(t) - 1)])


def sargam_notes(plan, weights_lines):
	"""
	The note names to chant for the NEW verse, line by line: for each of its
	syllables, the reciter's svara at that position (reused position by
	position, as correct_pitch does), split into two names where the reciter
	moves between two notes. A heavy syllable split in two gives two light
	names, a light one two half-light names (weight "h"). A syllable with no
	clear pitch in the recording takes the note before it.
	"""
	ref = plan.reference_syllables
	ref_t, ref_curve = _reference_curve(plan)
	pauses = set(plan.reference_pauses)
	lines, k, last = [], 0, "Sa"
	for weights in weights_lines:
		line = []
		for w in weights:
			r = ref[k % len(ref)]
			parts = r.svara.split("→") if r.svara else [last]
			if len(parts) == 1:
				line.append(SargamNote(parts[0], w, r.start, r.end))
			else:
				turn = _turn_time(ref_t, ref_curve, r, svara_hz(parts[0], plan.sa_hz), svara_hz(parts[1], plan.sa_hz))
				half = "l" if w == "g" else "h"
				line.append(SargamNote(parts[0], half, r.start, turn))
				line.append(SargamNote(parts[1], half, turn, r.end))
			last = parts[-1]
			line[-1].breath_after = (k % len(ref)) in pauses
			k += 1
		lines.append(line)
	return lines


def sargam_text(note_lines):
	"""The note names in Devanagari, one line per pāda, for Gemini to read."""
	out = []
	for i, line in enumerate(note_lines):
		end = " ॥" if i % 2 else " ।"
		out.append(" ".join(SPOKEN_DEV[n.name.split(" ")[-1]] for n in line) + end)
	return "\n".join(out)


def build_sargam_prompt(note_lines):
	"""
	The style instruction for chanting the note names: like build_style_prompt,
	level and steady, with three lengths counted in whole beats (long 4,
	short 2, quick 1) so that no length is a fraction of a beat.
	"""
	word = {"g": "long", "l": "short", "h": "quick"}
	numbered = []
	for i, line in enumerate(note_lines, start=1):
		parts = []
		for j, n in enumerate(line):
			parts.append(f"{SPOKEN_ROMAN[n.name.split(' ')[-1]]} ({word[n.weight]})")
			if n.breath_after and j < len(line) - 1:
				parts.append("(breath)")
		numbered.append(f"Line {i}: " + " · ".join(parts))
	return (
		"Chant these sargam note names (sā re ga ma pa dha ni) slowly and steadily, each name "
		"one syllable, but entirely on one single steady note: keep the pitch level from the "
		"first name to the last, with no melody, no rise and fall, and no vibrato. "
		"A long name gets four beats, a short name two beats and a quick name one beat. "
		"Keep the beat even and never rush the quick names. Take a short breath where marked, "
		"and pause at the end of each line, longer at the end of each half-verse.\n\n"
		+ "\n".join(numbered)
	)


def correct_sargam(wav_bytes, note_lines, plan):
	"""
	Put the reciter's melody, and the reciter's timing, on Gemini's chanted
	note names.

	The WAV is cut into the names (cut_by_syllables, as for a verse), then
	re-rendered by WORLD on a new time line: each name lasts as long as its
	note does in the recording, scaled to Gemini's overall pace, while the
	gaps between names (consonant gaps, breaths, line-end pauses) keep
	Gemini's own lengths. Over each name, the pitch is the reciter's own
	curve over that note, moved into the voice's register. Returns (WAV bytes,
	notes); a per-note check goes to the server's terminal.
	"""
	import pyworld

	x, fs = read_wav_bytes(wav_bytes)
	track, f0 = analyse_audio(x, fs, WORLD_FRAME_SECONDS)
	t = track.times
	if not find_sung_segments(t, track.f0):
		raise ValueError("Could not find any singing in the recited audio.")
	notes = [n for line in note_lines for n in line]
	spans, _ = cut_by_syllables(track, ["".join(n.weight for n in line) for line in note_lines])
	sp = pyworld.cheaptrick(x, f0, t, fs)
	ap = pyworld.d4c(x, f0, t, fs)

	# The new time line, as matching knots on the old (input) and new (output)
	# time axes: each name's span gets its note's length; gaps are kept.
	sung_here = sum(e - b for b, e in spans)
	sung_there = sum(n.ref_end - n.ref_start for n in notes)
	pace = sung_here / max(sung_there, 1e-3)
	knots_in, knots_out = [0.0], [0.0]
	out_spans = []
	for (b, e), n in zip(spans, notes):
		gap_start = knots_out[-1] + (b - knots_in[-1])
		length = max(0.04, (n.ref_end - n.ref_start) * pace)
		knots_in += [b, e]
		knots_out += [gap_start, gap_start + length]
		out_spans.append((gap_start, gap_start + length))
	knots_in.append(float(t[-1]))
	knots_out.append(knots_out[-1] + (float(t[-1]) - knots_in[-2]))
	t_out = np.arange(0.0, knots_out[-1], WORLD_FRAME_SECONDS)
	pos = np.clip(np.interp(t_out, knots_out, knots_in) / WORLD_FRAME_SECONDS, 0, len(t) - 1)
	i0 = np.floor(pos).astype(int)
	i1 = np.minimum(i0 + 1, len(t) - 1)
	frac = (pos - i0)[:, None]
	sp_out = np.ascontiguousarray((1 - frac) * sp[i0] + frac * sp[i1])
	ap_out = np.ascontiguousarray((1 - frac) * ap[i0] + frac * ap[i1])
	f0_out = f0[np.rint(pos).astype(int)]

	# Target pitch over each name: the reciter's curve over its note, moved
	# so that the melody's middle sits at the voice's middle.
	ref = plan.reference_syllables
	ref_pitches = [p for r in ref for p in (r.pitch_start, r.pitch_end) if p]
	speaker = track.f0[np.isfinite(track.f0)]
	shift = float(np.median(speaker)) / float(np.median(ref_pitches))
	ref_t, ref_curve = _reference_curve(plan)
	target = np.full_like(f0_out, np.nan)
	for (b, e), n in zip(out_spans, notes):
		inside = (t_out >= b) & (t_out < e)
		if ref_curve is not None:
			u = n.ref_start + (t_out[inside] - b) / max(e - b, 1e-3) * (n.ref_end - n.ref_start)
			target[inside] = shift * np.interp(u, ref_t, ref_curve, left=np.nan, right=np.nan)
		hole = inside & np.isnan(target)
		target[hole] = svara_hz(n.name, plan.sa_hz * shift)
	new_f0 = _finish_pitch_line(target, f0_out, wobble=0.0)
	out = pyworld.synthesize(new_f0, sp_out, ap_out, fs, frame_period=WORLD_FRAME_SECONDS * 1000)
	out = out / max(1e-9, np.abs(out).max()) * 0.9

	# Check each name's pitch in the output, for the terminal.
	out_track, _ = analyse_audio(out, fs, WORLD_FRAME_SECONDS)
	misses, report = 0, []
	for k, ((b, e), n) in enumerate(zip(out_spans, notes)):
		inside = (out_track.times >= b) & (out_track.times < e) & np.isfinite(out_track.f0)
		want_in = (t_out >= b) & (t_out < e) & np.isfinite(target)
		if not inside.any() or not want_in.any():
			report.append(f"{k + 1} {n.name}: no pitch")
			continue
		want = float(np.median(target[want_in]))
		got = float(np.median(out_track.f0[inside]))
		off = 1200 * math.log2(got / want)
		misses += abs(off) > 100
		report.append(f"{k + 1} {n.name}: {b:5.2f}-{e:5.2f}s  wanted {want:5.0f}  got {got:5.0f} ({off:+.0f} cents)")
	print(f"[recite] sargam: {len(notes) - misses} of {len(notes)} names within 100 cents of the reciter's (median) pitch", file=sys.stderr)
	print("\n".join("[recite]   " + r for r in report), file=sys.stderr)
	return write_wav_bytes(out, fs), [
		f"{len(notes)} note names, timed and pitched as the reciter sings them "
		f"(at {1 / pace:.2f}× the recording's speed)."
	]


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


def plan_recitation(V, audio_path, transliterator, reference_V=None, sa_hz=None):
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
	syllables, sa_hz, coverage, n_segments, pause_after, (ref_times, ref_f0), cut_note = hear_reference(
		audio_path, ref_weights_lines, reference_given=reference_V is not None, sa_hz=sa_hz,
		meter_label=V.meter_label,
	)
	notes.append(f"Took the recording to cover the {coverage}: {len(syllables)} syllables in {n_segments} sung stretches.")
	notes.append(cut_note)
	print(f"[recite] {cut_note}", file=sys.stderr)
	unvoiced = sum(1 for s in syllables if not s.svara)
	if unvoiced:
		notes.append(f"{unvoiced} syllable(s) had no clear pitch and were left without a svara.")
	# The reciter's in-line pauses (yati), counted within the first line.
	first = len(ref_weights_lines[0])
	yati = [i + 1 for i in pause_after if i < first - 1]
	prompt = build_style_prompt(syllable_lines, weights_lines, yati)
	return RecitationPlan(
		style_prompt=prompt, sa_hz=sa_hz, reference_syllables=syllables,
		coverage=coverage, notes=notes, reference_times=ref_times, reference_f0=ref_f0,
		reference_pauses=list(pause_after),
	)


def _width(text):
	"""Printed width of a string, not counting combining marks."""
	return sum(1 for ch in text if not unicodedata.combining(ch))


DOT_BELOW, DOT_ABOVE = "\u0323", "\u0307"  # combining marks


def shown_note(note):
	"""
	One note as shown to people, the octave as a dot under or over the vowel,
	as written sargam puts a dot below or above the note ("low Pa" -> "Pạ",
	"high Sa" -> "Sȧ"). The dot goes on the vowel rather than the consonant so
	it can't be read as a retroflex letter.
	"""
	mark = ""
	if note.startswith("low "):
		note, mark = note[4:], DOT_BELOW
	elif note.startswith("high "):
		note, mark = note[5:], DOT_ABOVE
	vowel = max(note.rfind(v) for v in "aei")  # "Ma'" ends in a tick, not its vowel
	return note[:vowel + 1] + mark + note[vowel + 1:]


def shown_svara(svara):
	"""
	A syllable's svara as shown to people. Inside this module it is "Ga",
	"low Pa" or "low Ga→low Pa" (the syllable slides from one note to the
	next); shown, the notes run together in the syllable's column, "GạPạ".
	"""
	return "".join(shown_note(n) for n in svara.split("→")) if svara else ""


def _sargam_rows(syllable_lines, weights_lines, svaras, pauses, times=None):
	"""
	Three aligned rows per line (syllables, – or ◡, svaras), with | after each
	syllable that a pause follows. `svaras` and `pauses` (a set of indices)
	count syllables through the whole verse; `times`, if given, holds each
	syllable's (start, end) for the line headings.
	"""
	blocks = []
	i = 0
	for n, (syls, weights) in enumerate(zip(syllable_lines, weights_lines), start=1):
		rows = ([], [], [])
		first = i
		for k, (syl, w) in enumerate(zip(syls, weights)):
			cells = (syl, "–" if w == "g" else "◡", shown_svara(svaras[i]) or "?")
			width = max(_width(c) for c in cells)
			for row, cell in zip(rows, cells):
				row.append(cell + " " * (width - _width(cell)))
			if i in pauses and k != len(syls) - 1:  # line ends need no mark
				for row in rows:
					row.append("|")
			i += 1
		heading = f"Line {n}"
		if times:
			heading += f"  ({times[first][0]:.1f}–{times[i - 1][1]:.1f} s)"
		blocks.append(heading + "\n" + "\n".join("  ".join(r).rstrip() for r in rows))
	return "\n\n".join(blocks)


def sargam_alignment(V, audio_path, transliterator, sa_hz=None):
	"""
	A recording's melody written out under its own syllables. Not used by
	the web app; kept for working out melodies offline, e.g.
	`sargam_alignment(MI.identify_meter(text), "clip.mp3", T)[0]`.

	`V` is Skrutable's result for the verse the recording sings. Returns
	(text, sa_hz, notes): for each line, three aligned rows of syllables,
	long (–) or short (◡), and svaras, with | where the reciter pauses.
	"""
	syllable_lines, weights_lines = scansion_lines(V, transliterator)
	syllables, sa_hz, _, n_segments, pause_after, _track, _cut = hear_reference(
		audio_path, weights_lines, reference_given=True, sa_hz=sa_hz,
	)
	text = _sargam_rows(
		syllable_lines, weights_lines, [s.svara for s in syllables], set(pause_after),
		times=[(s.start, s.end) for s in syllables],
	)
	notes = [
		f"Sa taken as {sa_hz:.0f} Hz, the note sung most; {n_segments} sung stretches.",
	]
	unvoiced = sum(1 for s in syllables if not s.svara)
	if unvoiced:
		notes.append(f"{unvoiced} syllable(s) had no clear pitch (shown as ?).")
	return text, sa_hz, notes


def sargam_for_verse(plan, syllable_lines, weights_lines):
	"""
	The reciter's svaras written under the NEW verse's syllables, position by
	position as correct_pitch uses them (a recording of half the verse is
	reused for the rest), with | where the reciter pauses.
	"""
	ref = plan.reference_syllables
	n = sum(len(w) for w in weights_lines)
	svaras = [ref[k % len(ref)].svara for k in range(n)]
	pauses = {k for k in range(n) if (k % len(ref)) in set(plan.reference_pauses)}
	return (
		f"Sa = {plan.sa_hz:.0f} Hz in the recording. A dot under a note is the octave below, over it the octave above.\n\n"
		+ _sargam_rows(syllable_lines, weights_lines, svaras, pauses)
	)


def pitch_graph(plan, syllable_lines, weights_lines, detail=None, points=12):
	"""
	Data for the page's pitch graph: for each syllable of the new verse, the
	reciter's pitch over the matching syllable of the recording ("ref") and,
	when a recitation was made, Gemini's pitch before ("before") and after
	("after") the correction (`detail` as filled by correct_pitch). Each is
	`points` samples across the syllable, in semitones from that curve's
	median over the verse (None where unvoiced), so curves sung in different
	registers and at different speeds line up column by column.
	"""
	ref = plan.reference_syllables
	n = sum(len(w) for w in weights_lines)

	def sample(times, f0, start, end):
		u = np.linspace(start, end, points, endpoint=False) + (end - start) / (2 * points)
		idx = np.clip(np.searchsorted(times, u), 0, len(times) - 1)
		return f0[idx]

	def curves(times, f0, spans):
		raw = [sample(times, f0, a, b) for a, b in spans]
		voiced = np.concatenate(raw)
		voiced = voiced[np.isfinite(voiced)]
		mid = float(np.median(voiced)) if len(voiced) else 1.0
		return [
			[None if not np.isfinite(v) else round(12 * math.log2(v / mid), 2) for v in c]
			for c in raw
		]

	ref_spans = [(ref[k % len(ref)].start, ref[k % len(ref)].end) for k in range(n)]
	ref_c = curves(plan.reference_times, plan.reference_f0, ref_spans) if plan.reference_f0 is not None else [None] * n
	before = after = [None] * n
	if detail and detail.get("spans"):
		spans = detail["spans"][:n]
		before = curves(detail["before"].times, detail["before"].f0, spans)
		after = curves(detail["after"].times, detail["after"].f0, spans)
	lines, k = [], 0
	for syls, weights in zip(syllable_lines, weights_lines):
		row = []
		for syl, w in zip(syls, weights):
			row.append({
				"text": syl, "weight": w, "svara": shown_svara(ref[k % len(ref)].svara),
				"ref": ref_c[k], "before": before[k] if k < len(before) else None,
				"after": after[k] if k < len(after) else None,
			})
			k += 1
		lines.append(row)
	return {"lines": lines}


def recording_path(assets_dir, meter_label_hk, reciter):
	"""The model recording's file, named as the melody player names it."""
	slug = re.sub(r"\.", "", reciter).replace(" ", "-")
	return f"{assets_dir}/melodies/{meter_label_hk}-{slug}.mp3"


if __name__ == "__main__":
	# Precompute the model recordings' analysis (see precompute_reference):
	#   python recitation.py                  every assets/melodies/*.mp3
	#   python recitation.py a.mp3 b.mp3      just these
	# Needs soundfile and pyworld (requirements-recite.txt); run again when a
	# recording is added or replaced.
	import glob
	paths = sys.argv[1:] or sorted(glob.glob("assets/melodies/*.mp3"))
	for path in paths:
		print(precompute_reference(path))
