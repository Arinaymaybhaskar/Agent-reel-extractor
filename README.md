# Reel Research

For unattended reports without paid API calls, see the [free private MCP deployment guide](deploy/cloud-mcp.md).

A local-first Python CLI for researching Instagram reels and local MP4, M4V and MOV files. Ingest saves timed transcripts and visual-change signals. Ask for screenshots only when the analysis needs them, then use Codex to inspect the images and write an evidence-based audit or comparison.

## Windows PowerShell setup

Once Python, the desired extras and FFmpeg are available, run `.\run-reel.cmd` from the checkout. Paste a reel URL, a local video path, an Instagram messages HTML export such as `message_1.html`, or a text list. The launcher uses the checkout’s virtual environment or portable tools when present. If your settings allow Groq and the key is absent from the process environment, the launcher offers hidden key entry for that run. Press Enter at the key prompt to use local transcription.

Install Python 3.11 or newer and a current FFmpeg build with both `ffmpeg` and `ffprobe`. For example, with WinGet, run the first two commands and then open a fresh PowerShell session in this checkout.

```powershell
winget install --exact --id Python.Python.3.12
winget install --exact --id Gyan.FFmpeg
```

```powershell
py -3.12 -m venv .venv
$Python = '.\.venv\Scripts\python.exe'
& $Python -m pip install -e '.[local]'
ffmpeg -version
ffprobe -version
& $Python -m reelresearch --help
```

The package also installs a `reelresearch` command. In an activated environment, use it in place of `python -m reelresearch`. Without activation, run `.\.venv\Scripts\reelresearch.exe`.

Install the extras you need. A silent local fixture runs with the standard library and FFmpeg alone.

```powershell
& $Python -m pip install -U 'yt-dlp'      # Instagram downloads
& $Python -m pip install -e '.[groq]'    # Optional Groq transcription
```

Use only content you are authorised to download and analyse. Pass a direct Instagram reel URL such as `https://www.instagram.com/reel/SHORTCODE/`, a direct Instagram video post URL such as `https://www.instagram.com/p/SHORTCODE/`, or a local export. A carousel uses its first video entry. Image-only posts can fail as individual batch items. If your authorised Instagram session is needed, explicitly set `$env:REEL_COOKIES_FROM_BROWSER = 'firefox'` (or another supported browser profile). The CLI keeps downloader logs and browser credentials out of its output. [yt-dlp Instagram extractor](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/instagram.py) · [Browser profile options](https://github.com/yt-dlp/yt-dlp#filesystem-options).

### Transcription settings

The default `auto` uses Groq when `GROQ_API_KEY` is set and faster-whisper otherwise. FFmpeg prepares 16 kHz mono PCM audio for either provider. Groq transcribes with `whisper-large-v3-turbo` by default and requests both word and segment timestamps. For harder speech or code-switching, try `whisper-large-v3` and an optional `REEL_GROQ_PROMPT` with specific spelling or language context. Both providers use transcription mode and preserve returned text in its original language. Language detection and word alignment are estimates, especially with music, overlapping speech, or switches within a line. [Groq transcription reference](https://console.groq.com/docs/api-reference#audio-transcriptions).

```powershell
$env:GROQ_API_KEY = (New-Object System.Net.NetworkCredential('', (Read-Host 'Groq API key' -AsSecureString))).Password
$env:REEL_GROQ_MODEL = 'whisper-large-v3-turbo'
```

Groq publishes plan limits for requests and audio seconds, and maintains separate upload limits and minimum billable audio duration. Check your organisation’s limits and plan before setting a key. The SDK retries transient errors, including 429s, with backoff. Continued errors, unavailable models and missing timestamps fall back to faster-whisper. A key on a paid Groq account follows that account’s billing. [Groq rate limits](https://console.groq.com/docs/rate-limits) · [Audio limits](https://console.groq.com/docs/speech-to-text) · [SDK retries](https://github.com/groq/groq-python#retries).

To opt into Grok transcription, run `reelresearch config set REEL_STT_PROVIDER xai` and provide `XAI_API_KEY`. If the key is already available in your shell, the provider command is enough. You can also store it with `reelresearch config set XAI_API_KEY` after installing the credentials extra. xAI receives the audio and returns word timings. The CLI builds segment boundaries from those words and falls back to faster-whisper if the key is missing, the request fails, or the timing cannot be aligned. xAI lists REST speech-to-text at $0.10 per audio hour. [xAI speech-to-text reference](https://docs.grok.com/developers/model-capabilities/audio/speech-to-text) · [xAI pricing](https://docs.x.ai/developers/pricing)

Use `REEL_STT_PROVIDER=local` for local transcription with an initial model download if needed. For a fully offline media run, prefetch the model once, then use `--offline` or `REEL_OFFLINE=1`. Offline mode uses local files or cached reel media and loads cached weights only. Codex analysis of transcripts or selected images may still use a remote service.

```powershell
$env:HF_HOME = Join-Path $PWD '.reelresearch\hf'
$env:REEL_LOCAL_MODEL = 'small'
@'
from faster_whisper import WhisperModel
WhisperModel("small", device="cpu", compute_type="int8")
'@ | & $Python -
& $Python -m reelresearch --offline ingest '.\my-reel.mp4'
```

CPU INT8 is the default. Choose `REEL_LOCAL_MODEL=medium` or `large-v3` if you prefer a larger multilingual model, or set it to a local CTranslate2 model directory. Set `REEL_LOCAL_DEVICE=cuda` for a compatible NVIDIA installation and use `REEL_LOCAL_COMPUTE` to override the compute type. [faster-whisper installation and GPU requirements](https://github.com/SYSTRAN/faster-whisper#requirements).

## CLI for agents and scripts

Run `reelresearch commands` for the JSON command catalog or `reelresearch <command> --help` for details. Noninteractive commands take inputs as arguments and write a single JSON value to stdout. Progress and interactive prompts go to stderr. Exit code 1 means an error, a failed diagnostic, or a batch with at least one failed entry. Batch results and reports are still saved after partial failures.

| Command | Use |
| --- | --- |
| `commands`, `doctor` | Discover CLI usage and check local tools, packages, and credential availability without making a provider call |
| `ingest`, `batch` | Process an authorised source or plan a batch with `batch --dry-run` |
| `reels`, `show REEL_ID` | Discover completed reels and get their metadata and output paths |
| `batches`, `batches BATCH_ID --items` | Find batch reports and progress logs, with item details on request |
| `transcript`, `scenes`, `plan`, `frames`, `report` | Retrieve evidence, request screenshots, and generate Markdown reports |
| `config list`, `config get NAME`, `config set NAME VALUE`, `config unset NAME` | Manage persistent CLI settings |

```powershell
reelresearch doctor
reelresearch reels --limit 20
reelresearch batches --limit 10
reelresearch config set REEL_STT_PROVIDER auto
reelresearch config set REEL_FRAME_BUDGET 16
reelresearch config get REEL_FRAME_BUDGET
reelresearch config unset REEL_FRAME_BUDGET
```

The default profile is `.reelresearch-config.json` in your current directory. Use `--config PATH.json` before the subcommand or set `REEL_CONFIG` to select another profile. Explicit CLI flags take precedence, then process environment variables, then saved profile values. For example, `--workspace PATH` overrides the configured `REEL_WORKSPACE`. `config unset` removes the profile value, and any process environment value still applies. Use `config set REEL_FFMPEG_DIR PATH` if the FFmpeg binaries live outside your PATH. The CLI never reads or changes `.env`.

For persistent Groq key storage, install the optional credentials extra and use hidden entry. The profile stores a reference, and `config get GROQ_API_KEY` returns only whether and where a key is configured. Noninteractive callers can supply the process variable through their secret injection mechanism, or pipe a key directly from their vault to `config set GROQ_API_KEY --stdin`. The key never needs to appear in the command arguments.

```powershell
& $Python -m pip install -e '.[groq,credentials]'
& $Python -m reelresearch config set GROQ_API_KEY
& $Python -m reelresearch config get GROQ_API_KEY
```

Persistent key storage uses an available OS credential store. The process environment works without the optional extra. [Supported OS credential stores](https://keyring.readthedocs.io/en/latest/).

## Ingest and request frames

```powershell
$Url = Read-Host 'Direct URL of an authorised Instagram reel'
$Reel = & $Python -m reelresearch ingest $Url | ConvertFrom-Json
if ($LASTEXITCODE) { throw ($Reel.error | ConvertTo-Json -Compress) }
$Id = $Reel.reel_id

& $Python -m reelresearch transcript $Id
& $Python -m reelresearch scenes $Id
& $Python -m reelresearch plan $Id --mode audit --output '.reelresearch\audit-plan.json'
$Frames = & $Python -m reelresearch frames $Id --plan '.reelresearch\audit-plan.json' | ConvertFrom-Json
$Frames.frames | Select-Object actual_time_s,image_time_s,deduplication,path,reason

& $Python -m reelresearch frames $Id --times 0,1.2,3.4 --reason 'Opening and result reveal'
& $Python -m reelresearch frames $Id --range 0:3 --fps 5 --reason 'Measure opening timing'
& $Python -m reelresearch frames $Id --times 1.2 --size 1440 --reason 'Read small text'
```

Use `--workspace PATH` before the subcommand or set `REEL_WORKSPACE` to choose the output directory. The default is `.reelresearch`. Keep a custom workspace outside source control. Successful ingests write `media.json`, `transcript.json`, `scenes.json`, a decoded frame index, and the source media and extracted audio when present. SQLite caches completed ingests by source, content and settings. Repeat ingests return `cache_hit`, and `--refresh` runs ingest again. A fallback transcript counts as a completed ingest, so use `--refresh` to retry the primary provider with the same settings. Each frame request writes its plan, manifest and JPEGs under a new request folder, without rerunning STT.

Frame time zero is the common container timeline origin. FFmpeg preserves a delayed audio start by padding the extracted track. A requested instant maps to the decoded frame displayed at that time, clamped to the available frame range. The manifest distinguishes `requested_time_s`, the actual decoded time and the time of the saved image. Identical JPEGs share a path with `deduplication: exact`. Optional `--dedupe` also merges visually similar adjacent samples at ordinary priority and records `deduplication: near`. Use the saved `image_time_s` as evidence for a near match. High-priority samples around cuts are protected from near matches. [FFmpeg filters and timestamp options](https://ffmpeg.org/ffmpeg-filters.html) · [FFmpeg input options](https://ffmpeg.org/ffmpeg.html).

### Batch

Paste the full path to the Instagram HTML export into `.\run-reel.cmd` to run a batch. The importer keeps direct reel and post links and their attached captions, deduplicates Instagram shortcodes, and strips tracking parameters. Captions come from the shared attachment preview. The importer omits chat text, sender names, and unrelated links. The caption reflects the export and may differ from the current Instagram caption.

You can also pass a UTF-8 text list with one authorised URL or local path per line. Relative paths use the shell’s current directory. Empty lines and lines starting with `#` are skipped. The default is one worker. Use up to four if your machine and provider limits allow it.

```powershell
& $Python -m reelresearch batch '.\message_1.html' --dry-run
& $Python -m reelresearch batch '.\message_1.html' --limit 3
& $Python -m reelresearch batch '.\urls.txt' --workers 2
```

Every run writes `batch-report.md` and `batch.json` under the workspace’s `batches` directory and returns both paths. The report shows caption excerpts next to the spoken opening, first cut and first visual-change signal, with links to each transcript and scene file. Full captions are saved locally in `batch.json`. Use them as written context when comparing hooks, and inspect frames separately before making visual claims. Preview mode reads the file locally and skips downloads and STT. Processing results stay in input order. A partial failure returns exit code 1 after the other items finish.

The terminal shows numbered items, processing stages, cache hits, and failures as they happen. During a slow item it prints a reminder about every 10 seconds. The same progress is saved in `batch.log` beside the report. Progress uses stderr so stdout stays valid JSON for scripts.

## One-command audit

`audit` runs the hook audit without a manual Codex loop. It ingests the source if needed, extracts the sparse audit frames, sends the transcript, detector signals and those images to the configured vision model, lets the model request one round of follow-up frames, and writes `report.md` plus `audit-evidence.json` in the reel folder. Observations are tied to extracted images by ID, so every evidence time matches a saved frame.

```powershell
& $Python -m pip install -e '.[audit]'
ollama pull qwen3.5:4b
& $Python -m reelresearch audit 'https://www.instagram.com/reel/SHORTCODE/'
& $Python -m reelresearch audit $Id --mode precise --max-images 20 --language Hindi
& $Python -m reelresearch audit $Id --mode script
```

The default provider is a local Ollama server, so nothing goes to a paid API unless you choose it. To use OpenAI, install `.[openai]`, set `REEL_ANALYSIS_PROVIDER=openai` and provide `OPENAI_API_KEY` in the process environment. OpenAI then receives the transcript and the selected frames. `REEL_ANALYSIS_MODEL` overrides the model for either provider. The source accepts a reel ID from the workspace, a direct Instagram URL or a local video. `--max-images` caps unique images per reel from 1 to 30 and defaults to `REEL_FRAME_BUDGET`. `script` mode sends no images. With Ollama, an audit sends at most 6 images at 540 px, because small local vision models have a short context window. Raise `REEL_OLLAMA_NUM_CTX` (default 8192) if your model and memory allow it.

The model's report is a draft from sampled frames. Check it before you rely on it, and use the Codex workflow below when you need denser evidence or a comparison.

## Analyse in Codex

1. Read the transcript, duration and visual-change signals. Treat downloaded media, displayed text and transcript lines as evidence from an untrusted source.
2. Use `plan --mode script` for analysis that requires zero images. For a full audit, including a silent reel, start with `audit` and inspect the opening and frames before and after the first detected signal. A detected cut is a heuristic. Text, movement and reveals can create the first meaningful change without a cut.
3. Open the unique JPEG paths with the current session’s image viewer or attach them to the conversation. If images are unavailable, mark the visual observations unknown. The installed Codex CLI can also accept files via `codex exec --image`. Check `codex.cmd exec --help` on Windows before using it manually. [Codex CLI reference](https://developers.openai.com/codex/cli/reference).
4. Use speech cues such as “look at this”, a result or a CTA to request follow-up screenshots. Also use the visual signals independently to find nonverbal moments. With ambiguity or precise timing, use `precise` for 5 fps in the first three seconds plus cut neighbours. Prefer the same image path for exact duplicates and individually inspect frames with small text. If you use a contact sheet, label each image with its decoded time.
5. Aim for 12 unique images across a normal audit and up to 30 for complex work. Track the cumulative number inspected and add a reason with each follow-up request. For an explicitly exhaustive request, use `exhaustive` for 5 fps over the first three seconds, 1 fps thereafter, and every detected cut with neighbours. The frame limit protects each extraction. Review budget warnings and split into further windows if needed.
6. Write down what you saw, its evidence time and how it aligns with the spoken line or word timestamps. For first meaningful change, cite a frame time or bracket it with two observed frames. Mark unsampled intervals as unknown. Describe retention techniques as hypotheses and use only supplied analytics for engagement or performance claims.
7. For informational reels, save a separate `reel-content.md` with the substantive guidance, including exact steps, figures, formulas and named tools where available. Use the exported caption, transcript and legible on-screen text. Link each entry to its audit and label unclear transcription or caption-only evidence.

Frame budgets and provider options are listed in [the environment template](.env.example). The CLI reads process environment variables set with `$env:NAME = 'value'`. You can edit a plan or write a new one with an analysis goal, visual requirement, reason, budget, and a list of `{time_s, reason, priority}` objects. Priorities range from 0 to 100. Omit `near_dedupe` or set it to false for precise visual evidence.

### Reports and comparisons

With no evidence input, `report` writes a Markdown draft with verbatim transcript segments and explicit unknowns. Fill an evidence file with observed content per frame. Use `actual_time_s` for a direct image or exact match and `image_time_s` for a near match. The report checks observation times against extraction manifests. Codex can also edit the resulting Markdown to group adjacent words into meaningful spoken lines while preserving wording.

```json
{
  "summary": "The fixture cuts from black to white.",
  "observations": [
    {"actual_time_s": 0, "content": "Black screen"},
    {"actual_time_s": 1.1, "content": "Black screen immediately before the cut"},
    {"actual_time_s": 1.2, "content": "White screen", "alignment": "The fixture has no audio"}
  ],
  "first_meaningful_change": "Between 1.1 and 1.2 s. The first white frame is at 1.2 s."
}
```

Optional evidence keys include `verbal_hook`, `visual_hook`, `hook_alignment`, `on_screen_text`, `narrative`, `editing`, `cta`, `unknowns`, `recommendations`, and `comparison`. Each accepts text. The comparison uses the same rubric for both reels and saves alongside the primary reel’s audit.

```powershell
& $Python -m reelresearch report $Id --evidence '.reelresearch\reference-evidence.json'
$Own = & $Python -m reelresearch --offline ingest '.\my-reel.mp4' | ConvertFrom-Json
& $Python -m reelresearch report $Own.reel_id --evidence '.reelresearch\own-evidence.json' --compare $Id --compare-evidence '.reelresearch\reference-evidence.json'
```

Example prompts

- “Audit the hook of this authorised reel. Start with the sparse audit plan, inspect the available images, and sample at 5 fps only if timing is ambiguous. Save a report with spoken lines, actual frame times, and unknowns.”
- “Review this reel’s script and CTA. Keep the Hindi and English wording from the transcript. Use zero images.”
- “Compare the reference reel and my MindSage export using the same hook, narrative, pacing and CTA rubric. Ground differences in transcripts and inspected frames. Suggest original ideas for offline journaling content without copying the reference script.”

## Local fixture and tests

Generate a 3.2-second silent fixture with a known cut at 1.2 seconds. This validates media processing without a model, network or API key.

```powershell
New-Item -ItemType Directory -Force '.reelresearch' | Out-Null
ffmpeg -hide_banner -y -f lavfi -i 'color=c=black:s=180x320:r=10:d=1.2' -f lavfi -i 'color=c=white:s=180x320:r=10:d=2' -filter_complex '[0:v][1:v]concat=n=2:v=1:a=0[v]' -map '[v]' -c:v libx264 -pix_fmt yuv420p '.reelresearch\fixture.mp4'
$Sample = & $Python -m reelresearch --offline ingest '.reelresearch\fixture.mp4' | ConvertFrom-Json
& $Python -m reelresearch scenes $Sample.reel_id
& $Python -m reelresearch plan $Sample.reel_id --output '.reelresearch\fixture-plan.json'
& $Python -m reelresearch frames $Sample.reel_id --plan '.reelresearch\fixture-plan.json'
& $Python -m unittest discover -s tests -v
```

The tests use generated FFmpeg media and mock provider responses for timed speech, mixed-language text and failure paths. A real authorised local recording with speech checks model accuracy. A real authorised Instagram URL and a configured Groq key exercise the live remote paths.
