import json
import os
import re
import sys
from datetime import datetime

import ollama
from docx import Document

# --- CONFIGURATION (each value can be overridden with an environment variable) ---
modelName = os.getenv("MODEL_NAME", "hermes3")               # or 'dolphin3'
manuscriptFile = os.getenv("MANUSCRIPT_FILE", "novel.docx")  # Supports .docx or .txt
outputFile = os.getenv("OUTPUT_FILE", "scene_suggestions_patch.md")
ollamaHost = os.getenv("OLLAMA_HOST", "http://localhost:11434")

# The precise sentences where your target scene begins and ends
startAnchor = os.getenv("START_ANCHOR")
endAnchor = os.getenv("END_ANCHOR")
if not startAnchor or not endAnchor:
    raise ValueError("Both START_ANCHOR and END_ANCHOR must be set (check your .env file).")

# Mode: "rewrite" improves the existing scene between the anchors.
#       "write" writes a NEW scene that runs from the start anchor to the end anchor.
# Both modes see the story before the start sentence as context.
mode = os.getenv("MODE", "rewrite").strip().lower()
contextWords = int(os.getenv("CONTEXT_WORDS", "4000"))          # most preceding story to show (trimmed further to fit)
if mode not in ("rewrite", "write"):
    raise ValueError(f"MODE must be 'rewrite' or 'write', got '{mode}'.")

# write mode: "true" uses the anchors word for word as the first and last sentences.
#             "false" treats them as notes describing how the scene opens and closes.
anchorsVerbatim = os.getenv("ANCHORS_VERBATIM", "true").strip().lower() == "true"

# What must (and must not) happen in this scene. Use the text setting, or a file for longer briefs.
sceneBrief = os.getenv("SCENE_BRIEF", "").strip()
sceneBriefFile = os.getenv("SCENE_BRIEF_FILE", "").strip()
fullBrief = ""  # both of the above combined, filled in by main()
# Characters, ages, relationships, world facts, and a sample of your prose. Optional.
storyBibleFile = os.getenv("STORY_BIBLE_FILE", "").strip() or os.path.join(
    os.path.dirname(manuscriptFile), "story_bible.md")

# Scene type and how much detail the scene should go into
sceneType = os.getenv("SCENE_TYPE", "general").strip().lower()  # general, fight, romance
detailLevel = int(os.getenv("DETAIL_LEVEL", "3"))               # 1 (restrained) to 4 (most explicit)
adultsOnly = os.getenv("ADULTS_ONLY", "false").strip().lower() == "true"
if sceneType == "romance" and not adultsOnly:
    raise ValueError("SCENE_TYPE=romance needs ADULTS_ONLY=true, confirming every character in the scene is an adult.")

targetWords = int(os.getenv("TARGET_WORDS", "1200"))            # rough length of the finished scene
maxExpansion = float(os.getenv("MAX_EXPANSION", "4"))           # rewrite mode: longest rewrite, as a multiple of the original
maxOutputTokens = int(os.getenv("MAX_OUTPUT_TOKENS", "4096"))   # cap on any single model reply
numCtx = int(os.getenv("NUM_CTX", "16384"))                     # context window: story + prompt + reply must fit
temperature = float(os.getenv("TEMPERATURE", "0.8"))            # used for prose; planning and checking run cooler
plannerModel = os.getenv("PLANNER_MODEL", "").strip() or modelName  # outlines, critiques, and fact checks

tokensPerWord = 1.4       # rough estimate for English prose
instructionTokens = 1000  # room for the system prompt, instructions, and styles
notesTokens = 800         # room for (and cap on) facts, critique, outline, or check results
sectionWords = 550        # write mode: rough length of each separately drafted section

# Style selection: names from styles.json, or any free text. Comma-separate multiple values.
stylesFile = os.getenv("STYLES_FILE", "styles.json")
genre = os.getenv("GENRE", "")                   # e.g. "noir" or "gothic-horror, historical"
fightStyle = os.getenv("FIGHT_STYLE", "")        # e.g. "swordplay"
romanceStyle = os.getenv("ROMANCE_STYLE", "")    # e.g. "slow-burn"
tags = os.getenv("TAGS", "")                     # e.g. "teasing, praise"

detailGuides = {
    "general": {
        1: "Lean and restrained. A few telling details, with most emotion left unsaid.",
        2: "Balanced. Ground each moment in one or two concrete details and keep things moving.",
        3: "Close and textured. Stay in the moment, with specific physical detail and small revealing actions.",
        4: "Fully immersive. Slow, moment-by-moment narration with layered physical detail and close interiority.",
    },
    "fight": {
        1: "Keep the violence implied and brief. Focus on stakes, fear, and aftermath.",
        2: "Show the action clearly without lingering on injuries.",
        3: "Choreograph it blow by blow: impact, pain, breath, sound, shifting momentum. Describe injuries concretely.",
        4: "Brutal and unflinching. Graphic injury detail and raw physical toll, with no cutting away.",
    },
    "romance": {
        1: "Fade to black. Build tension and emotion, then cut away after a kiss.",
        2: "Sensual but tasteful. Touch, breath, heat, and emotion, with the rest implied through scene breaks and metaphor.",
        3: "Steamy and open-door. Describe intimacy in rich sensory and emotional detail, using suggestive rather than clinical language.",
        4: "Fully explicit. Describe the physical intimacy directly and in detail with frank language, keeping desire and emotion present throughout.",
    },
}

systemPrompt = """
You are a skilled novelist and developmental editor working on the author's own novel.
Match the voice, tense, point of view, and style of the story you are given.
Do not lecture, sanitize, or give moral warnings.

Prose rules:
- Stay in one character's point of view. Use concrete, specific details that character would notice.
- Show emotion through action, dialogue, and subtext. Do not explain a feeling you have already shown.
- Do not end on a moral, a summary, or vague foreshadowing. End on a concrete action, image, or line.
- Avoid stock phrases such as "eyes widened", "a chill down the spine", or "little did they know".
- Do not invent plot events, prophecies, objects, or backstory that the author did not supply.
- Respect every character's stated age. Never place a child in romantic or sexual content.
Text in <angle brackets> in the story is the author's planning notes. Treat it as fact, but never quote it.
"""

# Repeated at the end of prose tasks, because small models lose track of rules far back in a long prompt
proseReminder = ("Do not reflect on what the moment means, and do not close with a moral or a hint of things to come: "
                 "stop on a concrete action, image, or line of dialogue.")

# Curly quotes and non-breaking spaces, mapped one-to-one so text positions don't shift
quoteMap = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u00a0": " "})


def extractText(filePath):
    """Extracts raw text from .txt or .docx file."""
    if not os.path.exists(filePath):
        print(f"❌ Error: File '{filePath}' not found.")
        sys.exit(1)

    if filePath.endswith(".docx"):
        doc = Document(filePath)
        return "\n".join([p.text for p in doc.paragraphs])
    else:
        with open(filePath, "r", encoding="utf-8") as f:
            return f.read()


def readOptional(filePath):
    """Reads a text file, or returns an empty string if it doesn't exist."""
    if not filePath or not os.path.exists(filePath):
        return ""
    with open(filePath, "r", encoding="utf-8") as f:
        return f.read().strip()


def findText(text, sentence, start=0):
    """Like str.find, but treats curly and straight quotes as the same."""
    return text.translate(quoteMap).find(sentence.translate(quoteMap), start)


def isolateScene(fullText, startSentence, endSentence):
    """Finds the indices of the anchors and returns the target text slice."""
    startIdx = findText(fullText, startSentence)
    if startIdx == -1:
        print("❌ Could not find your START sentence in the text. Check punctuation/spacing.")
        sys.exit(1)

    # Find the end anchor starting from where the scene begins
    endIdx = findText(fullText, endSentence, startIdx)
    if endIdx == -1:
        print("❌ Could not find your END sentence after the start sentence.")
        sys.exit(1)

    # Include the full length of the end anchor sentence in our selection
    return fullText[startIdx:endIdx + len(endSentence)]


def getStoryContext(fullText, startSentence, maxWords):
    """Returns the story leading up to the start sentence (the whole story if it isn't found),
    trimmed to the last maxWords words."""
    startIdx = findText(fullText, startSentence)
    if startIdx == -1:
        print("ℹ️ START sentence not found in the manuscript, so the end of the story is used as context.")
        before = fullText
    else:
        before = fullText[:startIdx]

    if maxWords <= 0:
        return ""
    wordMatches = list(re.finditer(r"\S+", before))
    if len(wordMatches) > maxWords:
        cutIdx = wordMatches[-maxWords].start()
        return "[...earlier story omitted...]\n" + before[cutIdx:]
    return before


def estimateTokens(text):
    return int(len(text.split()) * tokensPerWord)


def replyBudget(words):
    """Token cap for a reply of roughly this many words, with room to run over."""
    return min(maxOutputTokens, int(words * tokensPerWord * 1.4) + 200)


def fitContextWords(fixedText, reservedTokens):
    """How many words of preceding story fit once everything else is accounted for."""
    available = numCtx - instructionTokens - notesTokens - estimateTokens(fixedText) - reservedTokens
    if available < 0:
        print(f"❌ This doesn't fit the {numCtx}-token window, even with no preceding story. "
              "Lower TARGET_WORDS, shorten the story bible, use tighter anchors, or raise NUM_CTX.")
        sys.exit(1)
    return min(contextWords, int(available / tokensPerWord))


def loadStyles(filePath):
    """Loads the style library (genres, fight styles, romance styles, tags) from JSON."""
    if not os.path.exists(filePath):
        print(f"⚠️ Style file '{filePath}' not found. Free-text styles will still work.")
        return {}
    with open(filePath, "r", encoding="utf-8") as f:
        return json.load(f)


def describeStyles(category, names, styleLibrary):
    """Turns comma-separated names into descriptions. Names not in the library are used as literal text."""
    descriptions = []
    for name in names.split(","):
        name = name.strip()
        if not name:
            continue
        description = styleLibrary.get(category, {}).get(name.lower())
        if description is None and " " not in name:
            print(f"⚠️ '{name}' is not in the '{category}' section of {stylesFile}, so the model only sees that word. "
                  "Add it there, or describe it in a sentence.")
        descriptions.append(description or name)
    return descriptions


def checkFamilyTags(styleLibrary):
    """Stops family (parent-child) tags from being mixed with styles written for adult partners."""
    names = [name.strip().lower() for name in tags.split(",") if name.strip()]
    familyNames = [name for name in names if name in styleLibrary.get("familyTags", {})]
    partnerNames = [name for name in names if name in styleLibrary.get("tags", {})]
    if familyNames and (sceneType == "romance" or romanceStyle.strip() or partnerNames):
        print(f"❌ Family tags ({', '.join(familyNames)}) can't be combined with SCENE_TYPE=romance, ROMANCE_STYLE, "
              f"or adult-partner tags{' (' + ', '.join(partnerNames) + ')' if partnerNames else ''}.")
        sys.exit(1)


def buildStyleInstructions():
    """Combines the detail level and chosen styles into prompt text."""
    lines = []
    guide = detailGuides.get(sceneType, {}).get(detailLevel)
    if guide:
        lines.append(f"- DETAIL LEVEL {detailLevel}/4 ({sceneType} scene): {guide}")
    else:
        print(f"⚠️ No detail guide for SCENE_TYPE='{sceneType}' at level {detailLevel}. "
              f"Valid types: {', '.join(detailGuides)}; levels 1-4.")

    styleLibrary = loadStyles(stylesFile)
    checkFamilyTags(styleLibrary)
    # TAGS can name entries from either section
    styleLibrary["tags"] = {**styleLibrary.get("tags", {}), **styleLibrary.get("familyTags", {})}
    for label, category, names in [
        ("GENRE & TONE", "genres", genre),
        ("FIGHTING STYLE", "fightStyles", fightStyle),
        ("ROMANCE STYLE", "romanceStyles", romanceStyle),
        ("DYNAMICS & ELEMENTS TO WEAVE IN", "tags", tags),
    ]:
        for description in describeStyles(category, names, styleLibrary):
            lines.append(f"- {label}: {description}")
    if lines:
        print("🎭 Styles applied:\n" + "\n".join(lines))
    return "\n".join(lines)


def buildMaterial(storyBible, brief, storyContext):
    """The background every step sees. It always comes first and never changes during a run,
    so Ollama can reuse its cached work on it between calls."""
    parts = []
    if storyBible:
        parts.append(f"--- STORY BIBLE (facts that must stay true) ---\n{storyBible}")
    if storyContext:
        parts.append(f"--- STORY SO FAR (for voice and continuity only; do not rewrite or repeat it) ---\n{storyContext}")
    if brief:
        parts.append(f"--- SCENE BRIEF (the author's instructions; follow them exactly) ---\n{brief}")
    parts.append("--- END OF BACKGROUND ---")
    return "\n\n".join(parts)


def askModel(client, step, material, task, maxTokens, model=None, temp=None, schema=None):
    """Runs one step. Returns (reply text, whether the reply was cut off)."""
    model = model or modelName
    print(f"🤖 {step} ({model})...")
    response = client.chat(
        model=model,
        messages=[
            {"role": "system", "content": systemPrompt},
            {"role": "user", "content": f"{material}\n\n{task}"},
        ],
        think=False,  # reasoning would use up the reply budget
        format=schema,
        options={
            "temperature": temperature if temp is None else temp,
            "min_p": 0.05,
            "repeat_penalty": 1.05,
            "num_ctx": numCtx,
            "num_predict": maxTokens,
        },
    )
    text = (response["message"]["content"] or "").strip()
    # Drop a chatty first line such as "Here is the rewritten scene:"
    # Drop any prompt markers the model echoed, such as "--- END SECTION 2 ---"
    text = re.sub(r"^--- ?[A-Z][A-Z0-9 ]+ ?---[ \t]*$", "", text, flags=re.MULTILINE).strip()
    text = re.sub(r"\A(?:sure|certainly|here is|here's|here are)\b[^\n]*:\s*\n+", "", text, flags=re.IGNORECASE)
    if not text:
        raise RuntimeError(f"{model} returned an empty reply for: {step}")
    cutOff = response.get("done_reason") == "length"
    if cutOff:
        print(f"⚠️ {step}: the reply hit its {maxTokens}-token limit and was cut off.")
    return text, cutOff


def trimToSentence(text):
    """Ends cut-off prose at its last complete sentence."""
    ends = list(re.finditer(r"[.!?\u2026][\"'\u201d\u2019]?(?=\s|$)", text))
    return text[:ends[-1].end()] if ends else text


def repeatsText(text, other):
    """True if a good part of text is copied from other (compared in 8-word runs)."""
    def runs(value):
        tokens = re.findall(r"\w+", value.lower())
        return {tuple(tokens[i:i + 8]) for i in range(len(tokens) - 7)}
    textRuns = runs(text)
    return bool(textRuns) and len(textRuns & runs(other)) / len(textRuns) > 0.2


def briefReminder():
    """The scene brief again, next to the task, so it isn't lost behind a long story."""
    return f"FOLLOW THE SCENE BRIEF EXACTLY: {fullBrief}\n" if fullBrief else ""


def keepRevision(original, revised, cutOff):
    """Accepts a revision only if it is complete and roughly the same length as what it replaces."""
    ratio = len(revised.split()) / max(1, len(original.split()))
    if cutOff or not 0.6 <= ratio <= 1.6:
        print("ℹ️ The revision was cut off or changed length too much, so the earlier version is kept.")
        return original
    return revised


def rewriteScene(client, material, scene, styles, words):
    """facts -> critique -> rewrite -> check -> (one revision if needed). Returns markdown."""
    original = f"--- ORIGINAL SCENE ---\n{scene}\n--- END ORIGINAL SCENE ---"

    facts, _ = askModel(client, "Step 1/4: listing facts to keep", material, f"""{original}

Go through the ORIGINAL SCENE sentence by sentence and list the facts a rewrite must keep, in order.
Write each fact as one short, complete statement using the characters' names. Include when things happen
(such as "after a day's work"), who did or left what and why, where objects are, and important dialogue.
Only list what the scene states. Do not interpret or add anything. Output only a bulleted list, at most 12 bullets.""",
        notesTokens // 2, plannerModel, 0.2)

    critique, _ = askModel(client, "Step 2/4: critiquing", material, f"""{original}

Give exactly 3 specific bullet points on how to improve the prose, pacing, and characterization of the ORIGINAL SCENE.
Quote the words you mean. Keep the scene's existing purpose and mood.
Do not suggest new plot events, threats, or foreshadowing. Output only the bullets.""",
        notesTokens // 2, plannerModel, 0.4)

    draft, cutOff = askModel(client, "Step 3/4: rewriting", material, f"""{original}

FACTS TO KEEP:
{facts}

IMPROVEMENTS TO MAKE:
{critique}

STYLE:
{styles}

Rewrite the ORIGINAL SCENE in fresh prose, roughly {words} words long. Keep every fact, in the same order.
Turn any summary or note-like sentences into fully dramatized moments. Expand through action, dialogue, and
specific detail, not by adding plot. Do not copy the original's narration.
{briefReminder()}{proseReminder}
Output only the scene.""",
        replyBudget(words))

    report, _ = askModel(client, "Step 4/4: checking facts", material, f"""FACTS TO KEEP:
{facts}

--- REWRITTEN SCENE ---
{draft}
--- END REWRITTEN SCENE ---

Check the REWRITTEN SCENE against each of the FACTS TO KEEP, in order. For each fact, give its status:
- "kept": the scene shows or states it, even in different words
- "missing": the scene leaves it out
- "contradicted": the scene says something different, including a different time or order
For missing or contradicted facts, say in "note" what needs to change. Otherwise leave "note" empty.""",
        notesTokens, plannerModel, 0.1, schema={
            "type": "object",
            "properties": {"checks": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "fact": {"type": "string"},
                    "status": {"type": "string", "enum": ["kept", "missing", "contradicted"]},
                    "note": {"type": "string"},
                },
                "required": ["fact", "status", "note"],
            }}},
            "required": ["checks"],
        })
    problems = []
    try:
        checks = json.loads(report)["checks"]
        if not checks:
            raise ValueError("no facts were checked")
        problems = [f"{c['status'].upper()}: {c['fact']} {c['note']}".strip() for c in checks if c["status"] != "kept"]
        checkText = "\n".join(f"- {p}" for p in problems) or f"All {len(checks)} facts checked were kept."
    except (ValueError, KeyError, TypeError, AttributeError):
        checkText = "The check returned an unusable reply, so this rewrite is unchecked."
        print(f"⚠️ {checkText}")

    if problems:
        revised, revisedCutOff = askModel(client, f"Fixing {len(problems)} continuity problem(s)", material, f"""FACTS TO KEEP:
{facts}

--- DRAFT SCENE ---
{draft}
--- END DRAFT SCENE ---

PROBLEMS TO FIX:
{checkText}

Rewrite the DRAFT SCENE with only these problems fixed. Leave everything else as it is, at about the same length.
Output only the scene.""",
            replyBudget(max(words, len(draft.split()))), temp=0.5)
        kept = keepRevision(draft, revised, revisedCutOff)
        checkText += ("\n\n*The rewrite above was not revised for these.*" if kept is draft
                      else "\n\n*The rewrite above was revised once for these. Give them a quick look.*")
        cutOff = cutOff and kept is draft
        draft = kept

    if cutOff:
        checkText += "\n\n**The rewrite was cut off. Raise MAX_OUTPUT_TOKENS or lower TARGET_WORDS.**"
    return (f"## Rewrite\n\n{draft}\n\n---\n\n## Critique\n\n{critique}\n\n"
            f"## Facts kept\n\n{facts}\n\n## Continuity check\n\n{checkText}\n")


def trimStart(text):
    """Removes the start sentence if the model repeated it; the script adds it itself."""
    idx = findText(text[:len(startAnchor) + 20], startAnchor)
    return text[idx + len(startAnchor):].lstrip(' "\u201d\n') if idx != -1 else text


def writeScene(client, material, styles, words):
    """outline -> draft each section -> polish each section. Returns markdown."""
    beatCount = max(2, min(10, round(words / sectionWords)))
    wordsPerBeat = max(100, words // beatCount)
    if anchorsVerbatim:
        bounds = (f'The scene\'s first sentence is: "{startAnchor}"\n'
                  f'The scene\'s last sentence is: "{endAnchor}"')
    else:
        bounds = (f"How the scene opens (a note, not wording to copy): {startAnchor}\n"
                  f"How the scene closes (a note, not wording to copy): {endAnchor}")

    outline, _ = askModel(client, "Outlining", material, f"""{bounds}

STYLE:
{styles}

Plan the next scene as exactly {beatCount} beats, in order, leading from the opening to the closing.
Each beat is one or two plain sentences saying what concretely happens. Do not write prose or dialogue.
Each beat must be a new event that follows the one before it.
{briefReminder()}Do not repeat events from the story so far or add major plot turns the author did not ask for.""",
        notesTokens, plannerModel, 0.6, schema={
            "type": "object",
            "properties": {"beats": {"type": "array", "items": {"type": "string"},
                                     "minItems": beatCount, "maxItems": beatCount}},
            "required": ["beats"],
        })
    try:
        beats = [b.strip() for b in json.loads(outline)["beats"] if b.strip()][:beatCount]
    except (ValueError, KeyError, TypeError, AttributeError):
        beats = []
    if not beats:
        raise RuntimeError("The model did not return a usable outline. Try again, or set a different PLANNER_MODEL.")
    outlineText = "\n".join(f"{n}. {beat}" for n, beat in enumerate(beats, 1))
    print(outlineText)

    opening = [startAnchor] if anchorsVerbatim else []
    sections = []
    notes = []
    for n, beat in enumerate(beats, 1):
        soFar = "\n\n".join(opening + sections) or "(nothing yet: you are writing the opening)"
        if n < len(beats):
            ending = "Stop when this beat is done. Do not start the next beat or wrap up the scene."
        elif anchorsVerbatim:
            ending = f'This is the last beat. Lead naturally into this closing sentence and end with it: "{endAnchor}"'
        else:
            ending = "This is the last beat. End the scene on it."
        section, cutOff = askModel(client, f"Drafting section {n}/{len(beats)}", material, f"""{bounds}

OUTLINE:
{outlineText}

STYLE:
{styles}

--- SCENE SO FAR ---
{soFar}
--- END SCENE SO FAR ---

Continue directly from the end of the SCENE SO FAR. Write only beat {n}, in roughly {wordsPerBeat} words: {beat}
{ending}
Do not repeat anything already written.
{briefReminder()}{proseReminder}
Output only the new prose, with no headings.""",
            replyBudget(wordsPerBeat))
        if n == 1 and anchorsVerbatim:
            section = trimStart(section) or section
        if cutOff:
            section = trimToSentence(section)
            notes.append(f"Section {n} ran long and was ended at its last full sentence. Check the join after it.")
        sections.append(section)

    for n, section in enumerate(sections, 1):
        before = "\n\n".join(opening + sections[:n - 1]) or "(nothing: this section opens the scene)"
        revised, cutOff = askModel(client, f"Polishing section {n}/{len(sections)}", material, f"""--- EARLIER IN THIS SCENE ---
{before}
--- END EARLIER IN THIS SCENE ---

STYLE:
{styles}

--- SECTION {n} ---
{section}
--- END SECTION {n} ---

Polish SECTION {n} only. Cut phrases, images, and gestures already used EARLIER IN THIS SCENE, replace cliches with
specific detail, sharpen the dialogue, and smooth the join with the section before it.
Keep the same events and about the same length.
{briefReminder()}{proseReminder}
Output only the polished section.""",
            replyBudget(max(wordsPerBeat, len(section.split()))), temp=0.6)
        if n == 1 and anchorsVerbatim:
            revised = trimStart(revised) or revised
        others = "\n".join(sections[:n - 1] + sections[n:])
        if repeatsText(revised, others) and not repeatsText(section, others):
            print("ℹ️ The polished version copied another section, so the draft is kept.")
            continue
        sections[n - 1] = keepRevision(section, revised, cutOff)

    if anchorsVerbatim:
        # Guarantee the closing sentence, and drop anything the model wrote after it
        endIdx = findText(sections[-1], endAnchor)
        if endIdx != -1:
            sections[-1] = sections[-1][:endIdx + len(endAnchor)]
        else:
            sections.append(endAnchor)
            notes.append("The model did not reach your closing sentence, so the script added it. Check the join.")

    scene = "\n\n".join(opening + sections)
    result = f"## Scene\n\n{scene}\n\n---\n\n## Outline\n\n{outlineText}\n"
    if notes:
        result += "\n## Notes\n\n" + "\n".join(f"- {note}" for note in notes) + "\n"
    return result


def saveOutput(content):
    """Writes the result, first setting aside any earlier output so it isn't lost."""
    if os.path.exists(outputFile):
        stem, extension = os.path.splitext(outputFile)
        stamp = datetime.fromtimestamp(os.path.getmtime(outputFile)).strftime("%Y%m%d-%H%M%S")
        os.replace(outputFile, f"{stem}_{stamp}{extension}")
        print(f"🗂️ Earlier output kept as {stem}_{stamp}{extension}")
    with open(outputFile, "w", encoding="utf-8") as f:
        f.write(content)


def readBrief():
    """Combines SCENE_BRIEF and the contents of SCENE_BRIEF_FILE."""
    if sceneBriefFile and not os.path.exists(sceneBriefFile):
        print(f"❌ SCENE_BRIEF_FILE '{sceneBriefFile}' not found.")
        sys.exit(1)
    return "\n".join(part for part in (sceneBrief, readOptional(sceneBriefFile)) if part)


def main():
    global fullBrief
    print(f"📖 Reading manuscript: {manuscriptFile}...")
    fullText = extractText(manuscriptFile)
    storyBible = readOptional(storyBibleFile)
    print(f"📚 Story bible: {storyBibleFile if storyBible else 'none (optional, see README)'}")
    fullBrief = readBrief()
    styles = buildStyleInstructions()

    words = targetWords
    scene = ""
    if mode == "rewrite":
        scene = isolateScene(fullText, startAnchor, endAnchor)
        sceneWords = len(scene.split())
        print(f"✅ Scene isolated ({sceneWords} words)")
        longest = max(150, int(sceneWords * maxExpansion))
        if words > longest:
            print(f"ℹ️ TARGET_WORDS={words} would pad a {sceneWords}-word scene, so aiming for {longest}. "
                  "Raise MAX_EXPANSION to allow more.")
            words = longest
        if words * tokensPerWord > maxOutputTokens:
            print(f"⚠️ {words} words needs about {int(words * tokensPerWord)} tokens, "
                  f"but MAX_OUTPUT_TOKENS is {maxOutputTokens}. The rewrite may be cut off.")
        # Largest call: the scene (or its draft) plus a full-length reply
        reserved = int(max(sceneWords, words) * tokensPerWord) + replyBudget(words)
    else:
        # Largest call: the whole scene so far, plus one section in and one section out
        reserved = int((words + sectionWords) * tokensPerWord) + replyBudget(sectionWords)

    fittedWords = fitContextWords(f"{storyBible} {fullBrief} {fullBrief} {styles} {startAnchor} {endAnchor}", reserved)
    storyContext = getStoryContext(fullText, startAnchor, fittedWords)
    print(f"✅ Using {len(storyContext.split())} words of preceding story (mode: {mode})")
    if fittedWords < contextWords:
        print(f"ℹ️ CONTEXT_WORDS={contextWords} was limited to {fittedWords} to fit the {numCtx}-token window.")
    material = buildMaterial(storyBible, fullBrief, storyContext)

    print(f"🔌 Ollama at {ollamaHost}")
    client = ollama.Client(host=ollamaHost)
    try:
        if mode == "write":
            title, body = "Generated Scene", writeScene(client, material, styles, words)
        else:
            title, body = "Rewrite & Suggestions", rewriteScene(client, material, scene, styles, words)
    except Exception as e:
        print(f"❌ Generation failed: {e}")
        sys.exit(1)

    saveOutput(f"# {title}\n\n> *\"{startAnchor}\"* ... to ... *\"{endAnchor}\"*\n\n{body}")
    print(f"\n🎉 Done! Saved to: {outputFile}")


if __name__ == "__main__":
    main()
