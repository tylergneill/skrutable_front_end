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
pip install librosa google-genai
./launch.sh --recite
```

The Gemini key goes in `.env` at the repo root (gitignored), which
`--recite` loads:

```
GEMINI_API_KEY="..."
```

An exported `GEMINI_API_KEY` works too.

Then identify the meter of a verse, pick a reciter in the melody player, and
press **Recite (local)**. **Prompt only** skips Gemini and shows the style
prompt, which can be pasted into AI Studio by hand. Without a key, Recite
also falls back to the prompt.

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
   verse into the optional box makes the cut use its real syllables.
3. **Name the svaras.** Sa is the pitch most phrase endings agree on. Each
   syllable gets the nearest sargam name, or "A→B" for a glide.
4. **Build the prompt and synthesize.** The prompt follows the wording that
   worked in AI Studio, plus one line per pāda of
   `syllable (long|short, svara)`. The verse goes to Gemini in Devanagari;
   the WAV comes back and plays in the page.

## Known limits

- The Gemini call has not been tested from the development container (no key
  there); the prompt path has, on the repo's śārdūlavikrīḍita and
  mandākrāntā recordings.
- A recording with speech or an intro before the verse (e.g. H.V. Nagaraja
  Rao's) gives too many stretches and a poor cut. Trimming it, or giving its
  text, would help.
- The reciters gave permission for playback on the site only. Ask them before
  any public use of output made in their style.
- Gemini can copy a voice only with that person's recorded consent, so the
  prebuilt voices are used.
