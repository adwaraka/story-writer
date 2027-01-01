# Scene Editor

Writes or rewrites a scene in your manuscript using a local Ollama model. Ollama runs natively on
your Mac (for GPU speed); only the script runs in Docker.

## Setup

1. Put your manuscript in `./data/` (default name: `novel.docx`).
2. Make sure Ollama is running and the model is pulled: `ollama pull hermes3`
3. Edit `.env`. It holds every setting: anchors, scene type, detail level, styles, model.
   (`.env` is a hidden file. In Finder press Cmd+Shift+. to show it.)

Keep `.env` values **unquoted** and comments on their own lines, so `docker compose` and
`docker run --env-file` read it identically.

Output is written to `./data/scene_suggestions_patch.md`.

## Run with Docker Compose

```bash
docker compose build
docker compose run --rm scene-editor
```

Rebuild whenever you change `sceneEditor.py`, since the script is baked into the image.
Changes to `.env` and `styles.json` take effect immediately, with no rebuild.

## Run with plain Docker (no compose)

```bash
docker build -t scene-editor .

docker run --rm \
  --env-file .env \
  --add-host=host.docker.internal:host-gateway \
  -v "$(pwd)/data:/data" \
  -v "$(pwd)/styles.json:/app/styles.json:ro" \
  scene-editor
```

## One-off overrides

`-e` beats `.env` in both tools, so you can tweak a single run without editing the file:

```bash
docker compose run --rm -e SCENE_TYPE=fight -e DETAIL_LEVEL=3 -e FIGHT_STYLE=swordplay scene-editor

docker run --rm --env-file .env -e TAGS="teasing, praise" \
  --add-host=host.docker.internal:host-gateway \
  -v "$(pwd)/data:/data" -v "$(pwd)/styles.json:/app/styles.json:ro" scene-editor
```

## Modes

- `MODE=rewrite` (default): finds the scene between `START_ANCHOR` and `END_ANCHOR`, then lists the
  facts to keep, critiques it, rewrites it, and checks the rewrite against the facts (revising once if
  needed). Length is limited to `MAX_EXPANSION` times the original, to avoid padding.
- `MODE=write`: outlines a brand-new scene, drafts it section by section, then polishes each section.
  The anchors don't need to exist in the manuscript. With `ANCHORS_VERBATIM=true` they are the exact
  first and last sentences; with `false` they are notes about how the scene opens and closes.

Both modes show the model the story before the start sentence, up to `CONTEXT_WORDS` and trimmed to
fit `NUM_CTX`. Each run makes several model calls, so expect it to take minutes. Earlier output is
kept under a timestamped name.

## Guiding the story

- `SCENE_BRIEF` (or `SCENE_BRIEF_FILE`): what must, and must not, happen in this scene.
- `./data/story_bible.md` (optional): facts that hold for the whole book. Keep it short, for example:

```markdown
## Characters
- <Name>: age, role, and relationships. Two or three personality traits. How they speak.
- <Name>: age, role, and relationships. What they want, and what they hide.
## World
- Places, rules, and past events that must stay true.
## Voice
Third person, past tense. (Then paste 300-500 words of your best prose.)
```

`SCENE_TYPE=romance` also needs `ADULTS_ONLY=true`, confirming every character in the scene is an adult.

## Adding styles

Edit `styles.json` (genres, fightStyles, romanceStyles, tags, familyTags), or type free text straight
into the matching `.env` field.

Parent-child styles live in `familyTags` and are also set through `TAGS`, for example
`TAGS=parent-child-instruct, parent-child-quiet`. They can't be combined with romance settings or the
entries in `tags`, which are written for adult partners.
