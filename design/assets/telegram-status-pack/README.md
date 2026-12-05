# Aelys Companion — Telegram status emoji

Eight vector animations, each in violet and monochrome variants. Adapted from
the pill eyes and mood vocabulary in `firmware/companion/components/ui/face_moods.c`
and the palette in `face.c`. Timing and proportions are adapted for inline emoji;
this is not an exact export of the firmware renderer.

Scope: Phase 3, task 5 (Telegram), user-requested artwork only. No bot behavior,
credentials, policies, messages, or existing application files are modified.

## Files

- `adaptive/*.tgs`: monochrome shapes for a text-color adaptive emoji set.
- `violet/*.tgs`: fixed brand color, for a separate non-adaptive set.
- Matching `.json`: editable Lottie sources; `.png`: first-frame previews.
- `preview.gif`: actual rlottie renders, large and inline size, on dark chat cards.
- `manifest.json`: states, fallback emoji, filenames; IDs are null until upload.
- `aelys-status-pack.zip`: both sets and import notes.

States: idle, thinking, typing, searching, working, done, error, waiting.
Progress animations are indeterminate; they do not imply a numeric completion percentage.

## Import

1. Open https://t.me/Stickers and create a custom emoji set with `/newemojipack`.
2. Choose animated emoji. Upload the eight `.tgs` files from one variant as files,
   using the fallback emoji in the manifest when prompted.
3. For the monochrome set use `/adaptive` during creation. Do not enable this for
   the violet set. Complete the naming/publication prompts.
4. Retrieve the published set with Bot API `getStickerSet`; map each returned
   `custom_emoji_id` to the corresponding state. Do not assume the IDs in advance.

For inline use, send HTML such as:

```html
<tg-emoji emoji-id="ACTUAL_UPLOADED_CUSTOM_EMOJI_ID">🤔</tg-emoji> Думаю…
```

Change the status on actual state transitions using `editMessageText`, not on
every animation frame. Telegram plays the animation. Actual playback also depends
on the client's animation/power settings. Use ordinary emoji/text as fallback.

Current Bot API permits custom emoji in directly sent private/group/supergroup
messages when the bot owner has Telegram Premium, or for bots with additional
usernames purchased on Fragment. Account eligibility is not checked here.
Publication, real Telegram acceptance and runtime integration remain pending.

## Validation and rebuild

The pack uses 512×512 vector canvases, 60 FPS, 3-second loops, transparent
backgrounds, basic shape layers only, and compressed files below 64 KB.
No images, masks, expressions, text layers or parametric star shapes are included.
`build.py` renders 60 samples per asset using rlottie and creates the preview.
The animation itself contains 180 frames; the GIF samples it at 20 FPS.

In an isolated Python environment install `Pillow` and `rlottie-python`, then run
`python build.py`. `validation.json` records local checks, not server acceptance.

Sources, checked 2026-11-20:
- https://core.telegram.org/stickers
- https://core.telegram.org/bots/api#formatting-options
- https://core.telegram.org/bots/api#createnewstickerset
