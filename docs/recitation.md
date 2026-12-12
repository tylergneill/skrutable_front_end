# AI recitation (local-only experiment)

When Skrutable has identified a verse's meter and a model recording exists for
that meter, this asks Gemini's TTS model to recite the new verse in the style
of the chosen recording: same meter rhythm, same pauses, and the recording's
melody given as sargam names per syllable.

It is offered only when the server is started with `./launch.sh --recite`.
The Dockerfiles never set that flag, and its libraries are in their own
`requirements-recite.in` (compiled to `requirements-recite.txt`), not in
`requirements.in`, so the public site and its images are unchanged.

## Setup

```
pip install -r requirements-recite.txt
./launch.sh --recite
```

Each user can enter their own Gemini API key in the recite row, as on the
OCR page: it is sent with that request only and never stored. For your own
machine, a key in `.env` at the repo root (gitignored), which `--recite`
loads, stands in when the field is empty:

```
GEMINI_API_KEY="..."
```

An exported `GEMINI_API_KEY` works too.

With `--recite`, a second row appears under the melody player, laid out
like it: where the row above has its player, a Generate button; then "AI
recitation with Gemini voice" with a voice dropdown lined up under the
reciter dropdown; then the API key field at the far right, worded as on the OCR page ("API key
(required)", "Enter your Gemini API key"); a key in .env still stands in
when it is left empty.
Generate has Gemini chant the verse in the main text box on the melody of
the reciter picked in the row above. While it works, a progress bar (an
estimate, as on the OCR page) takes the button's place, and the player
takes the bar's place when the recitation comes back. Changing the voice or
the reciter brings Generate back, unless that pair was already made for
this verse: recitations are kept in the page until Identify Meter runs on
different text. Without any key, nothing plays and the row says so.

Under it, three sections open on demand, all filled from the same answer:

- **Pitch graph:** one column per syllable of the verse, with the reciter's
  pitch on the matching syllable of the recording (red), Gemini's chant as it
  came back (gray, dashed) and after re-pitching (blue), each in semitones
  from its own median. Drawn in the page as SVG, from `pitch_graph`.
- **Prompt sent to Gemini:** the style prompt, which can also be pasted into
  Google AI Studio by hand.
- **Sargam:** the reciter's svaras written under this verse's syllables,
  position by position as they are used (`sargam_for_verse`), with | where
  the reciter pauses. A syllable that moves from one note to another
  shows both, run together ("GạPạ"), with a dot under the vowel for the
  octave below Sa and over it for the octave above (`shown_svara`).
  Under the names is a second row like the first, "AI recitation of
  sargam with Gemini voice", with its own voice and Generate, using the
  key above (action `sargam`). It chants the note names themselves in the
  reciter's melody, one name per note, so a syllable sung on two notes
  gives two names. See "The sargam recitation" below.

`/api/recite` still takes an uploaded recording (`recording`) and its text
(`reference_text`), and `sargam_alignment` in recitation.py writes a
recording's melody under its syllables, both for working offline.

## How it works (`recitation.py`)

1. **Hear the recording.** WORLD's Harvest tracker (pyworld) finds the
   pitch, and frames more than 15 dB quieter than the median sung frame count
   as silence; silences of 0.2 s or more split it into sung stretches. This
   is done ahead of time: `make recitation-data` (or `python recitation.py
   [files]`) writes `<name>.pitch.json` beside each MP3 in `assets/melodies`
   (pitch to 0.1 Hz and loudness to 1 dB every 10 ms, 1.6 MB for all 81
   recordings), so the server never decodes audio for them. Run it again
   after adding or replacing a recording; one without a data file is
   analysed when first used. (Basic Pitch, which Unbraid uses, needs
   TensorFlow < 2.15.1 and won't install on Python 3.14; Harvest is
   monophonic, follows glides, and is the tracker WORLD itself uses.)
2. **Line up syllables.** The stretches are matched to the meter's long and
   short syllables by a small dynamic program that puts each pause where a
   steady tempo predicts it (long = 2 beats, short = 1, phrase ends a bit
   longer). Without the recording's own text, the new verse's scansion is
   used, which is exact for fixed-pattern meters. A text file beside the
   recording with the same name (`assets/melodies/upajAti-Madhura-Godbole.txt`
   next to its `.mp3`), holding the words it sings in any scheme Skrutable
   detects, makes the cut use its real syllables. When
   every line has the same pattern, the lines vote on where the in-line
   pause (yati) falls.

   A second cut finds the syllable edges in the audio itself (consonants,
   loudness dips, pauses), as for Gemini's audio in step 5, with pauses
   preferred at line ends. Without the recording's text, syllables whose
   length may differ from the new verse's are left free: each line's last,
   each upajāti line's first, and in anuṣṭubh all but the fifth to seventh.
   The two cuts are then checked against each other with no ground truth:
   chant repeats its tune line by line (all lines alike, or odd and even
   lines alike), so in a right cut each line's syllable pitches correlate
   with its twin line's. The cut whose lines agree better is kept, and the
   score goes to the terminal. Over the 18 recordings of anuṣṭubh, upajāti,
   vasantatilakā and śārdūlavikrīḍita, the mean score went from 0.60 (beats
   cut alone) to 0.72, and no recording scored lower.
3. **Name the svaras.** A chanting voice wanders up to half a semitone
   around each note and slides between notes, so naming each pitch by its
   nearest semitone splits one note into two names. Instead, all the sung
   pitch is pooled and its clusters are taken as the reciter's own few
   notes (Godbole's śārdūla uses five: low Dha, low Ni, Sa, Re, Ga). The note
   sung most is taken as Sa. Each half of a syllable is snapped to the
   nearest of those notes, and a syllable whose halves differ is a glide
   ("low Ni→Sa").
4. **Build the prompt and synthesize.** The prompt follows the wording that
   worked in AI Studio, plus one line per pāda of `syllable (long|short)`
   with the reciter's breaths. Gemini is asked to chant on one level note:
   it doesn't follow named notes anyway, and a level voice is easier to cut
   into syllables. The verse goes to Gemini in Devanagari.
5. **Put the melody on.** Gemini pauses wherever it likes, so its WAV is not
   cut by pauses and beats. Instead its own syllable edges are found
   (unvoiced consonants, loudness dips inside sung sound, and the pauses)
   and a dynamic program picks the edges that best fit the meter's long and
   short syllables at Gemini's tempo. Then the WORLD vocoder (pyworld) re-renders it with each syllable on the
   reciter's own pitch curve for that position (slides, turns and scoops
   included, stretched to Gemini's length for the syllable), keeping Gemini's
   voice and timing. The named svaras are only a fallback where the
   recording has no pitch. The melody is moved
   as a whole into the voice's own register.
   pyworld still imports pkg_resources, hence setuptools below 81.

## Known limits

- Gemini reliably keeps the rhythm and pronunciation but not named notes,
  which is why the melody is put on afterwards.
- A recording with speech or an intro before the verse (e.g. H.V. Nagaraja
  Rao's) gives too many stretches and a poor cut. Trimming it, or giving its
  text, would help.
- The reciters gave permission for playback on the site only. Ask them before
  any public use of output made in their style.
- Gemini can copy a voice only with that person's recorded consent, so the
  prebuilt voices are used.

## The sargam recitation

The note names are recited with the same trick as the verse: Gemini chants
them on one level note, then WORLD gives each name the reciter's pitch.
The difference is the rhythm. A verse has only long and short syllables,
but a syllable sung on two notes now gives two names, so the names come in
three lengths.

1. **Notes from the reciter** (`sargam_notes`). Each syllable of the verse
   takes the reciter's svara(s) on the matching syllable of the recording.
   A syllable that moves between two notes is split where the reciter's
   pitch turns (`_turn_time`: the point that best divides frames nearer the
   first note from frames nearer the second, kept within 20-80% of the
   syllable): a long syllable becomes two short names, a short one two
   quick names. A syllable the tracker heard no pitch on keeps the note
   before it. Where the reciter pauses, the name gets a breath after it.
2. **Prompt** (`build_sargam_prompt`, `sargam_text`). The names go to
   Gemini in Devanagari (सा रे ग म प ध नि), one line per verse line, with
   long, short and quick spelled out as four, two and one beats.
3. **Timing and pitch** (`correct_sargam`). Gemini's chant is cut at its
   note names (`cut_by_syllables`, with quick = half a short), and each
   name is stretched or squeezed to the length the reciter gave that note,
   at Gemini's overall pace. So the timing comes from the reciter even
   where Gemini evens it out. Each name then gets the reciter's pitch
   curve over that note, shifted to Gemini's register, as in step 5 above.
   The terminal prints the wanted and resulting pitch of every name.

