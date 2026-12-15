"""
Melody recordings in assets/melodies, and how their file names are read.

Every recording is named {meter}-{code}-{reciter}.mp3, for example

	anuSTubh-A1-Madhura-Godbole.mp3    a reciter's original
	anuSTubh-A2-Tyler-Neill.mp3        Tyler's re-recording of that melody

- meter is the meter's name in Harvard-Kyoto, as the melody player keys it
  (anuSTubh, AryA, vaMzastha ...), with no hyphen in it.
- code is a letter and a number. The letter names one reciter's version of
  that meter's melody (A, B, C ... in the melody player's order). The number
  says which recording of that version it is: 1 is the reciter's original,
  2 is Tyler's re-recording of it.
- reciter is the reciter's name with spaces as hyphens and dots dropped
  (H.V. Nagaraja Rao -> HV-Nagaraja-Rao), as reciter_slug makes it.

The melody player plays the originals (number 1). AI recitation is built only
on the re-recordings (number 2): a reciter's version can be generated once a
2 file with the same letter, and its precomputed .pitch.json, sit beside the
original. Versions are not assumed to differ: two reciters who sing a meter
the same way still each get their own letter.
"""

import os
import re

MELODIES_DIR = os.path.join("assets", "melodies")

# Which recording of a version the number in the code stands for.
ORIGINAL = 1
REGENERATION_BASE = 2

_NAME = re.compile(r"^(?P<meter>[^-]+)-(?P<letter>[A-Z])(?P<number>[0-9]+)-(?P<reciter>.+)\.mp3$")


def reciter_slug(reciter):
	"""The reciter's name as it appears in a file name: H.V. Nagaraja Rao -> HV-Nagaraja-Rao."""
	return reciter.replace(".", "").replace(" ", "-")


def parse_name(file_name):
	"""
	(meter, letter, number, reciter_slug) for a recording's file name, or None
	when the name doesn't follow {meter}-{code}-{reciter}.mp3.
	"""
	m = _NAME.match(file_name)
	if not m:
		return None
	return m["meter"], m["letter"], int(m["number"]), m["reciter"]


def melody_index(melodies_dir=MELODIES_DIR):
	"""
	What the page needs to find the recordings, read from the folder each
	time it's asked (the folder is small), so a newly added file shows
	without restarting the app:

		{"originals": {meter: {reciter_slug: stem}},
		 "generation": {meter: {reciter_slug: stem}}}

	A stem is a file name without .mp3. originals maps each reciter of a
	meter to their original recording, for the melody player. generation
	maps a reciter to the re-recording of their version that AI recitation
	builds on, listed only when that re-recording's .pitch.json exists, so
	Generate is greyed out for the rest.
	"""
	recordings = []
	for file_name in sorted(os.listdir(melodies_dir)) if os.path.isdir(melodies_dir) else []:
		parsed = parse_name(file_name)
		if parsed:
			recordings.append((file_name[:-len(".mp3")],) + parsed)

	originals, generation = {}, {}
	letters = {}  # (meter, letter) -> reciter_slug of the original
	for stem, meter, letter, number, reciter in recordings:
		if number == ORIGINAL:
			originals.setdefault(meter, {})[reciter] = stem
			letters[(meter, letter)] = reciter
	for stem, meter, letter, number, reciter in recordings:
		if number != REGENERATION_BASE or (meter, letter) not in letters:
			continue
		if os.path.exists(os.path.join(melodies_dir, stem + ".pitch.json")):
			generation.setdefault(meter, {})[letters[(meter, letter)]] = stem
	return {"originals": originals, "generation": generation}


def generation_recording_path(meter, reciter, melodies_dir=MELODIES_DIR):
	"""
	Path of the re-recording that AI recitation builds on for this reciter's
	version of the meter's melody, or None when there isn't one ready yet.
	"""
	stem = melody_index(melodies_dir)["generation"].get(meter, {}).get(reciter_slug(reciter))
	return os.path.join(melodies_dir, stem + ".mp3") if stem else None


def stem_for_old_name(file_name, melodies_dir=MELODIES_DIR):
	"""
	The current stem for a file name from before the codes were added
	({meter}-{reciter}.mp3, e.g. anuSTubh-Madhura-Godbole.mp3), or None.
	The published extension and old links still ask for those names, so
	the site keeps answering to them with the reciter's original.
	"""
	if not file_name.endswith(".mp3") or "-" not in file_name:
		return None
	meter, reciter = file_name[:-len(".mp3")].split("-", 1)
	return melody_index(melodies_dir)["originals"].get(meter, {}).get(reciter)
