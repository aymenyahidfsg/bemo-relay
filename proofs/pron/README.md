# Pronunciation A/B samples (21 December 2026)

Same sentence, same base voice (`ar-DZ-AminaNeural`), same BEMO chip filter.
Only the text sent to Speech changes.

- `*_before.wav` — raw reply text (what the cloud relay did before this work)
- `*_after.wav` — text after the shared pronunciation pass
  (`scripts/voice/bemo_voice.py` `plan_segments`: `pronunciation_ar` vocalisation,
  dialect letter fix `ڨ/گ → ق`, Latin → Arabic lexicon)

| pair | sentence | what to listen for |
|---|---|---|
| `qaf_guin` | ڨالك واش؟ راني ڨاعد هنا. | «ڨ» was dropped or turned into a glottal stop; now it is spoken as «ق» |
| `qaf_th` | قدام الحساس، ثبّت يدك شوية. | «ق» and «ث»: before they smear, after they are separate |
| `thalatha` | ثلاثة كؤوس، تسعة أقراص، وثمانية قروش. | numbers, «ث», hamza in «كؤوس» |
| `ayn` | عاد عاودها، ما تعاودهاش! | «ع» and the shadda: the weakest pair, listen and judge |

Machine check (faster-whisper `small`, base voice without the chip filter,
12 hard sentences): word error rate **0.403 → 0.363**, target words heard
correctly **25/39 → 27/39**, character similarity 0.825 → 0.771.
The full table, per sample, is in
`artifacts/b4_proof_pron/pron_eval_final.json` in the BEMO project, and the tool
is `scripts/b4/cloud/pron_eval.py`.
