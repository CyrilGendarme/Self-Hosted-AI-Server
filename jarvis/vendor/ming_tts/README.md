Ming-3.0-tts 0.5b, inference code of https://github.com/inclusionAI/Ming-3.0-tts at commit
c88c023ea6ccc08fd1e7a1d289cb6246c21deff1 (MIT license, see LICENSE; Ant Group). It is no Python package,
so what `ming_tts.MingTTS` needs is copied here; used by jarvis/engines/studio.py only.

Changes from the original:
- runs without a GPU: 32-bit floats, autocast on CUDA only (`ming_tts.py`, `modeling_bailingmm.py`);
- the attention mask keeps growing during generation: with transformers above 4.46 the original's
  one-column mask made it lose the text and never stop (`modeling_bailingmm.py`, `sample`);
- left out: `frontend/talker_tn` (number and date normalization for Chinese and English, needs pynini,
  which has no Windows package), the "tiny" model, fine-tuning and the command lines.
