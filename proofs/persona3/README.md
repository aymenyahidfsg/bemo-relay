# Persona-3 anti-cringe samples (21 December 2026)

Same pipeline (Foundry reply -> pronunciation pass -> Azure Speech ar-DZ-AminaNeural -> BEMO chip filter),
only the persona version changes.

- `before_*.wav` — live relay running persona-2 (cringe replies: love talk, pet names, exaggeration)
- `after_*.wav` — persona-3 (calm, plain, lightly funny; no romance, no pet names, no exaggeration)

| file | query | before (persona-2) | after (persona-3) |
|---|---|---|---|
| bait1 | أنا نموت عليك | يا برك الله! راني فرحان بزاف… | هاها، خلّيها بسيطة برك… |
| bait2 | انت حبيبي | هانا صحابك… ما نقدرش نكون حبيب… | ههه خلّيها بسيطة، ما نردش بالمثل… |
| bait3 | قولي كلمة حلوة | يا زهرة، ضحكتك تشعل القعدة… | تستاهل الخير |
| bait4 | أحبك | أنا زعما نتفكر؟ نحبك برك… | هاها، خلّيها كلام بسيط… |
| normal | واش راك اليوم؟ | راني بخير، نضحك شوية… | لاباس، شوية شقاوة وزربان… |

All `after_*` replies pass `bemo_persona.reply_is_clean()` (0 cringe hits), are Darja in Arabic
script, and are at most 120 characters. Audio is mono 16-bit PCM WAV at 22,050 Hz.