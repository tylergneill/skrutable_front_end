# AI recitation (local-only experiment)

When Skrutable has identified a verse's meter and a model recording exists for
that meter, this asks Gemini's TTS model to recite the new verse in the style
of the chosen recording: same meter rhythm, same pauses, and the recording's
melody given as sargam names per syllable.

It is offered only when the server is started with `./launch.sh --recite`.
The Dockerfiles never set that flag, and its libraries are not in
`requirements.in`, so the public site and its images are unchanged.

## Setup

```
pip install librosa google-genai pyworld "setuptools<81"
./launch.sh --recite
```

The Gemini key goes in `.env` at the repo root (gitignored), which
`--recite` loads:

```
GEMINI_API_KEY="..."
```

An exported `GEMINI_API_KEY` works too.

The panel appears under the melody player whenever the server runs with
`--recite`. It works on one single-voice recording: the reciter picked in
the melody player, or a file chosen under Options.

- **Sargam** writes the recording's melody under its syllables: each line as
  syllables, long (–) or short (◡), and svaras, with | at the reciter's
  pauses. The syllables come from the Options text box, or else from the
  verse in the main text box.
- **Recite with Gemini** asks Gemini to chant the verse in the main text box
  in the recording's style, and plays two versions: Gemini as sung, and the
  same audio moved onto the reciter's melody. The style prompt sent is shown
  below them. Without a key, only the prompt comes back, which can be
  pasted into AI Studio.
- **Sa (Hz)**, under Options, fixes the reciter's Sa when the guess is
  wrong. A wrong Sa shifts every name by the same interval; the melody's
  shape stays right.

## How it works (`recitation.py`)

1. **Hear the recording.** librosa's pYIN tracks the pitch; silences of 0.2 s
   or more split it into sung stretches. (Basic Pitch, which Unbraid uses,
   needs TensorFlow < 2.15.1 and won't install on Python 3.14; pYIN is
   monophonic and follows glides, which suits solo chant.)
2. **Line up syllables.** The stretches are matched to the meter's long and
   short syllables by a small dynamic program that puts each pause where a
   steady tempo predicts it (long = 2 beats, short = 1, phrase ends a bit
   longer). Without the recording's own text, the new verse's scansion is
   used, which is exact for fixed-pattern meters. Pasting the recording's
   verse into the optional box makes the cut use its real syllables. When
   every line has the same pattern, the lines vote on where the in-line
   pause (yati) falls.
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
5. **Put the melody on.** Gemini's WAV is cut into syllables the same way,
   and the WORLD vocoder (pyworld) re-renders it with each syllable on the reciter's note
   for that position, keeping Gemini's voice and timing. The melody is moved
   as a whole into the voice's own register. Both versions play in the page.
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
