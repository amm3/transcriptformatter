# Transcript Reformatter

A Python tool that uses OpenAI's API to reformat machine-transcribed audio/video text into clean, well-formatted paragraphs without changing any words.

## Features

- **Automatic Continuation**: Detects when responses are truncated and automatically requests continuation
- **Smart Output Cleaning**: Removes extraneous chat-like responses, keeping only the reformatted text
- **Speaker-Aware Processing**: Automatically detects and handles transcripts with speaker identification (DaVinci Resolve format)
- **Parenthetical Interjection Merging**: Intelligently merges audience reactions (laughing, applause) into surrounding speaker blocks
- **Flexible Sanity Checking**: Smart word-count verification with multiple rules for different chunk sizes
- **Fuzzy Word Matching**: Accepts plural variations and sound-alike corrections (their/there, parent/parents)
- **Paragraph-Level Timestamps**: When enabled, timestamps appear at every paragraph break for granular navigation
- **DaVinci Resolve Auto-Adjustment**: Automatically detects and adjusts DaVinci timelines (subtracts 1 hour offset)
- **Progress Status Updates**: Real-time progress reporting to STDERR independent of log verbosity
- **Configuration File Support**: Store API keys and settings in a config file
- **Multiple File Processing**: Process multiple transcripts in one command
- **Verbose Logging**: Optional debug output for troubleshooting

## Full Pipeline: `podcast_transcribe.py`

One command from podcast audio to the final transcript:

```bash
./podcast_transcribe.py "/Volumes/media/Podcasts/<show_name>/<episode_file>.mp3"
```

It runs these steps:

1. **Transcribe** the audio in DaVinci Resolve using [`resolve_transcribe.py`](https://github.com/amm3/resolve_transcribe). If the clip is already in the Resolve project and transcribed, it reuses that transcription.
2. **Identify unlabeled speakers** (segments labeled `Speaker 1517` or with no speaker) using `speaker_id.py`. It sends the show name, the episode title, the episode description and excerpts to OpenAI, with web search enabled. The title and description come from `<episode>.episode.json` (keys `episode_title` and `description`) when it exists; otherwise the title is the file name and there is no description.
3. **Confirm** each suggested name: accept, edit or skip it. With `--yes`, it accepts suggestions at or above `--min-confidence` without asking.
4. **Write the names back to Resolve** with `MediaPoolItem.SetTranscription()` (Resolve Studio 21.1.2+). Resolve enrolls new names in the project. The original transcription is backed up to the scratch directory first; if the write fails, that directory is kept and its path printed.
5. **Export** the Resolve-format transcript and save it next to the audio as `<episode>.resolve.txt` (see below).
6. **Reformat** it with `transcript_reformatter.py`. The output goes next to the audio file with a `.txt` extension, or to the path given with `-o`.

If the output file already exists, the episode is skipped before touching Resolve or the API unless you pass `-f`.

### Many episodes at once

Pass a directory (or several) and the script searches it recursively for audio files with no transcript yet: no `<episode>.txt` or `<episode>.md` next to them. Hidden files and directories are ignored, including the macOS `._episode.mp3` files that show up on network volumes.

```bash
./podcast_transcribe.py --list /Volumes/media/Podcasts   # just print what would be transcribed
./podcast_transcribe.py /Volumes/media/Podcasts          # transcribe all of them
./podcast_transcribe.py -j 3 /Volumes/media/Podcasts/Show another-episode.mp3
```

With more than one episode, the work is pipelined. Resolve can only transcribe one file at a time, so it works through the episodes one by one. Speaker identification and reformatting for finished episodes run in the background (`-j/--jobs` workers, default 2). Writing speaker names back to Resolve and exporting take a few seconds and happen between transcriptions. At most `jobs + 1` episodes are in progress at once, so if reformatting falls behind, Resolve waits.

A batch never prompts: speaker names are handled as with `--yes`. Resolve's `Speaker NNNN` labels are shared across the whole Resolve project, so the same label is the same voice in every episode. Once an episode in the run has a name for a label, later episodes use that name without asking OpenAI again, which keeps names consistent (no "Hank Paulson" in one episode and "Henry Paulson" in the next). Two episodes whose speaker identification runs at the same time can't share names with each other. A name saved earlier in an episode's own `<episode>.speakers.json` still takes priority. Each episode's messages are prefixed with `[n/total name]`. A failure ends only that episode; the run finishes with a summary and exits non-zero if any episode failed. If Resolve itself crashes or quits, no new episodes are started. Speaker identification and reformatting already running in the background still finish, and the summary says which episodes to rerun. Restart Resolve and run the same command again: episodes still without a transcript are picked up, and saved speaker names are reused. In a directory search, `-f` does not re-transcribe episodes that already have a transcript; it only applies to audio files named on the command line. Ctrl-C stops the batch and removes its temporary work directories. A transcription Resolve has already started keeps running there and is reused next time.

Useful options:

```bash
./podcast_transcribe.py --yes episode.mp3              # no prompts
./podcast_transcribe.py --no-apply episode.mp3         # rename in the output only, not in Resolve
./podcast_transcribe.py --skip-speaker-id episode.mp3  # old behaviour, without AI speaker ID
./podcast_transcribe.py --timestamps -o out.txt episode.mp3
```

### Files kept next to the episode

Unless you pass `--no-sidecars` (or set `sidecars = false` under `[pipeline]`), two working files are saved next to the audio file, wherever `-o` sends the final transcript:

| File | Contents |
| --- | --- |
| `<episode>.resolve.txt` | The full Resolve-format transcript: timecodes, speaker names, segment text. Saved before reformatting, so it survives a reformat failure. |
| `<episode>.speakers.json` | Speaker identification notes: for each unlabeled label, the AI suggestion, confidence, evidence, the final name and how it was decided (`accepted`, `edited`, `skipped`, `auto-accepted`, `auto-skipped`, or `batch-reused` with the `source` episode it came from), plus the model and whether the Resolve write worked (`resolve_write`). |

They're written atomically (a hidden `.<name>.tmp` file renamed into place), and they're replaced on each run without needing `-f`; `-f` only guards the final transcript.

On a rerun, labels already decided in `<episode>.speakers.json` reuse those decisions instead of calling OpenAI again (useful after a failed reformat, or when the Resolve write failed so the labels are still `Speaker 1517`). Pass `--redo-speakers` to ask again (for example after a description has been added to `<episode>.episode.json`).

The `<episode>.<tag>.<ext>` naming keeps these out of the qdrant-rag podcast loader, which only indexes `<episode>.txt` when `<episode>.<audio ext>` sits next to it.

### Scratch files

Everything else (the export before it's copied, the transcription backup) goes in a fresh temporary directory that is removed when the run ends. `--keep-work` keeps it and prints its path; `--work-dir PATH` uses a fixed directory and never deletes it (in a batch, each episode gets an `NNN-<episode>` subdirectory). The directory is also kept automatically when the Resolve speaker write fails, since it holds the backup of the original transcription.

The pipeline reads the same `transcript_reformatter.conf`, plus an optional `[pipeline]` section. See `transcript_reformatter.conf.example` for `resolve_transcribe_dir`, `speaker_id_model`, `min_confidence` and `sidecars`.

Each piece still runs on its own:

- `resolve_transcribe.py`: transcribe and export. Its `--rename-speaker 'Speaker 1517=Jane Doe'` option renames speakers in Resolve before exporting.
- `speaker_id.py transcript.txt`: print speaker suggestions for a Resolve-format transcript.
- `transcript_reformatter.py`: reformat only, as described below.

**Note on voice learning:** names written through the API are enrolled in the Resolve project. It has not yet been confirmed that this teaches Resolve the speaker's voice the way renaming in the Resolve UI does. If later episodes don't recognize the speaker, rename them once in the UI.

## Installation

1. **Install Python 3.7+** (if not already installed)

2. **Install required package**:
   ```bash
   pip install openai --break-system-packages
   ```

3. **Download the script files**:
   - `transcript_reformatter.py`
   - `transcript_reformatter.conf.example` (rename to `transcript_reformatter.conf`)

4. **Make the script executable** (Linux/Mac):
   ```bash
   chmod +x transcript_reformatter.py
   ```

## Configuration

1. **Edit the configuration file** (`transcript_reformatter.conf`):
   ```ini
   [openai]
   api_key = sk-your-actual-api-key-here
   model = gpt-6-luna
   reasoning_effort = none
   max_tokens = 16000
   temperature = 0.3
   max_continuations = 10
   ```

2. **Get your OpenAI API key**:
   - Go to https://platform.openai.com/api-keys
   - Create a new API key
   - Copy and paste it into the config file

3. **Configuration file lookup order**:
   - First: Same directory as the script
   - Second: Current working directory
   - Third: Path specified with `-c` option

## Usage

### Basic Usage

```bash
./transcript_reformatter.py transcript.txt
```

This will create `transcript_reformatted.txt` in the same directory.

### With Timestamps

```bash
./transcript_reformatter.py transcript.txt --timestamps
```

Adds timestamps at speaker changes AND paragraph breaks for granular navigation.

### Specify Output File

```bash
./transcript_reformatter.py transcript.txt -o output.txt
```

### Process Multiple Files

```bash
./transcript_reformatter.py file1.txt file2.txt file3.txt
```

### Use Custom Config File

```bash
./transcript_reformatter.py transcript.txt -c /path/to/my/config.conf
```

### Verbose Output

```bash
# Info level logging
./transcript_reformatter.py transcript.txt -v

# Debug level logging (shows API responses)
./transcript_reformatter.py transcript.txt -vv
```

### Advanced Options

```bash
# Skip sanity check (not recommended)
./transcript_reformatter.py transcript.txt --skip-sanity-check

# Disable DaVinci timestamp adjustment
./transcript_reformatter.py davinci_export.txt --timestamps --disable-timestamp-adjustment
```

## How It Works

1. **Reads your transcript file** containing raw machine-transcribed text
   - Automatically detects if transcript has speaker identification (DaVinci Resolve format)
   - Groups consecutive statements by the same speaker
   - Merges parenthetical interjections (audience reactions) into speaker blocks

2. **Sends to OpenAI API** with instructions to:
   - Reformat into logical paragraphs
   - Fix punctuation and line breaks
   - NOT change any words
   - Process each speaker's grouped text independently (if speakers detected)

3. **Monitors the response**:
   - If complete: saves the reformatted text
   - If truncated: automatically requests continuation
   - Repeats until complete or max_continuations reached
   - Shows progress updates to STDERR

4. **Cleans the output**:
   - Removes phrases like "Here is the reformatted text:"
   - Removes questions like "Would you like me to continue?"
   - Keeps only the actual reformatted transcript

5. **Performs flexible sanity check**:
   - Compares original and reformatted text word-by-word (per speaker if applicable)
   - Uses fuzzy matching to accept plural variations (parent→parents) and sound-alikes (their→there)
   - Applies different rules based on chunk size:
     - Small chunks (< 15 words): Always use original (protects lyrics/interjections)
     - Single word differences: Accept reformatted (filler word removal)
     - Large chunks (> 70 words) with < 6% difference: Accept reformatted
     - Otherwise: Use original text (safe fallback)
   - Creates detailed error log if issues found

6. **Adds timestamps** (if `--timestamps` flag used):
   - Detects DaVinci Resolve timelines (starting at 01:00:00:00)
   - Automatically subtracts 1 hour for YouTube compatibility (can be disabled)
   - Adds timestamps at speaker changes
   - Matches paragraphs back to original timestamps for granular navigation

7. **Saves the result** to a new file
   - With speaker attribution and optional timestamps
   - Creates error log (`.errors.txt`) if sanity check found issues

## Command-Line Options

```
positional arguments:
  files                 Transcript file(s) to process

optional arguments:
  -h, --help            Show help message
  -c CONFIG, --config CONFIG
                        Configuration file path
  -o OUTPUT, --output OUTPUT
                        Output file (default: input_reformatted.txt)
  --skip-sanity-check   Skip word comparison sanity check (not recommended)
  --timestamps          Include timestamps in output (at speaker and paragraph breaks)
  --disable-timestamp-adjustment
                        Disable automatic 1-hour subtraction for DaVinci Resolve timelines
  -v                    Print extra info (INFO level)
  -vv                   Print more extra info (DEBUG level)
```

## Configuration Options

### `[openai]` Section

- **`api_key`** (required): Your OpenAI API key
- **`model`** (default: `gpt-6-luna`): Which GPT model to use
  - Recommended: `gpt-6-luna` (OpenAI's model for focused, high-volume tasks, and its listed replacement for `gpt-4o` and `gpt-4.1`, which shut down on January 14, 2027)
- **`reasoning_effort`** (default: `none`): Reasoning effort for reasoning models (`none`, `low`, `medium`, `high`)
  - `none` behaves most like the older non-reasoning models and is enough for this task
  - Leave it blank for a non-reasoning model, which rejects the setting
- **`max_tokens`** (default: `16000`): Maximum response length
  - Sent as `max_completion_tokens`, which on reasoning models also counts reasoning tokens
  - Increase for longer transcripts
  - Decrease to save on API costs
- **`temperature`** (default: `0.3`): Response randomness (0.0-2.0)
  - Lower = more consistent
  - This task works best with low temperature
  - Only sent when `reasoning_effort` is `none` or blank; reasoning models reject it otherwise
- **`max_continuations`** (default: `10`): Maximum continuation attempts
  - Prevents infinite loops
  - 10 is usually more than enough

### Advanced Configuration (in script)

These can be edited at the top of `transcript_reformatter.py`:

```python
# Sanity Check Thresholds
SMALL_CHUNK_THRESHOLD = 15        # Chunks below this use original
SINGLE_WORD_DELTA_THRESHOLD = 1   # Accept if delta ≤ this
LARGE_CHUNK_THRESHOLD = 70        # Chunks above this use % rule
LARGE_CHUNK_PERCENT_THRESHOLD = 6.0  # Accept if diff < this %

# Status Reporting
STATUS_REPORT_CHUNK_INTERVAL = 5   # Report every N chunks
STATUS_REPORT_TIME_INTERVAL = 30   # Report every N seconds
```

## Examples

### Example 1: Simple Transcript

**Input** (`interview.txt`):
```
so uh the first thing i want to mention is that we've been working on
this for about six months now and the results have been pretty amazing
we started with just a basic prototype but then you know we realized
that we needed to expand the scope significantly now the interesting
part is how we approached the integration with the existing systems
that was probably the biggest challenge we faced because nothing was
documented properly and we had to reverse engineer most of it
```

**Command**:
```bash
./transcript_reformatter.py interview.txt
```

**Output** (`interview_reformatted.txt`):
```
So the first thing I want to mention is that we've been working on this for about six months now, and the results have been pretty amazing. We started with just a basic prototype, but then, you know, we realized that we needed to expand the scope significantly.

Now the interesting part is how we approached the integration with the existing systems. That was probably the biggest challenge we faced because nothing was documented properly and we had to reverse engineer most of it.
```

### Example 2: Speaker-Based Transcript with Timestamps

**Input** (`panel.txt`):
```
[01:00:08:15 - 01:00:22:10]
Jordan
 The challenge we're facing in the renewable energy sector is really about
 scaling up production while maintaining cost efficiency

[01:00:23:00 - 01:00:25:05]
 (Audience Laughter)

[01:00:26:00 - 01:00:42:18]
Jordan
 but I think we're getting there and the innovations we're seeing in battery
 technology are going to be the game changer we've been waiting for
```

**Command**:
```bash
./transcript_reformatter.py panel.txt --timestamps
```

**Output** (`panel_reformatted.txt`):
```
[00:00:08] **Jordan:**

[00:00:08] The challenge we're facing in the renewable energy sector is really about scaling up production while maintaining cost efficiency (Audience Laughter), but I think we're getting there, and the innovations we're seeing in battery technology are going to be the game changer we've been waiting for.
```

Note:
- DaVinci timestamp automatically adjusted (01:00:08 → 00:00:08)
- Audience reaction merged into Jordan's text
- Timestamp appears at speaker change but not duplicated on first paragraph

### Example 3: Long Transcript with Progress Updates

**Command**:
```bash
./transcript_reformatter.py keynote_speech.txt --timestamps -v
```

**Output** (to STDERR - progress updates):
```
STATUS: Starting to process: keynote_speech.txt
STATUS: Adjusting timestamps (-1 hour for DaVinci timeline)
STATUS: Processing chunk 1 of 52...
STATUS: Processing chunk 5 of 52...
STATUS: Processing chunk 10 of 52...
STATUS: Completed processing all 52 chunks
STATUS: Saving reformatted transcript...
STATUS: ✓ Saved: keynote_speech_reformatted.txt
```

**Output** (to STDOUT - logs with `-v`):
```
2025-11-03 09:15:22:INFO:Loading configuration from: transcript_reformatter.conf
2025-11-03 09:15:22:INFO:Transcript length: 48500 characters
2025-11-03 09:15:22:INFO:Detected DaVinci Resolve timeline (starts at 01:00:00:xx)
2025-11-03 09:15:22:INFO:Automatically subtracting 1 hour from all timestamps
2025-11-03 09:15:28:INFO:Processing chunk 1/52: Dr. Martinez
2025-11-03 09:15:35:WARNING:  ⚠ Chunk 15: 1 word difference, within tolerance
2025-11-03 09:15:42:OUTPUT:⚠ WARNING: 4 chunk(s) had word count differences
2025-11-03 09:15:42:OUTPUT:  Chunks with issues: 15, 28, 39, 47
2025-11-03 09:15:42:OUTPUT:  See error log for details
2025-11-03 09:15:42:OUTPUT:Reformatted transcript saved to: keynote_speech_reformatted.txt
2025-11-03 09:15:42:OUTPUT:Error log saved to: keynote_speech_reformatted.errors.txt
```

### Example 4: Fuzzy Matching Success

**Original chunk**: "The researcher studied there findings carefully"
**Reformed chunk**: "The researchers study their finding carefully"

**Result**:
```
✓ Accepted with fuzzy matching:
  - researcher → researchers (plural)
  - studied → study (tense variation)
  - there → their (sound-alike)
  - findings → finding (plural)
```

Sanity check passes because all variations are acceptable!

## Timestamp Features

### DaVinci Resolve Auto-Adjustment

DaVinci Resolve starts timelines at `01:00:00:00`. The script:
- Automatically detects DaVinci timelines (first timestamp between 01:00:00 and 01:05:00)
- Subtracts 1 hour from all timestamps for YouTube compatibility
- Can be disabled with `--disable-timestamp-adjustment`

**Example**:
- DaVinci: `[01:00:15:10]` → Output: `[00:00:15]`
- DaVinci: `[01:25:30:00]` → Output: `[00:25:30]`

### Paragraph-Level Timestamps

When `--timestamps` is enabled:
- Timestamps appear at speaker changes (in header)
- Timestamps appear at each paragraph break (for navigation)
- First paragraph doesn't duplicate speaker timestamp
- Timestamps matched to original timing via intelligent word matching

**Example**:
```
[00:03:45] **Dr. Chen:**

[00:03:45] First paragraph discussing quantum computing fundamentals...

[00:06:20] Second paragraph transitioning to practical applications...

[00:09:55] Final thoughts on future developments.
```

## Sanity Check System

### Flexible Rules

The sanity check uses intelligent rules based on chunk size:

1. **Small chunks (< 15 words)**: Always use original
   - Protects lyrics, short interjections from over-correction

2. **Single word difference**: Accept reformatted
   - Usually filler word removal ("um", "uh")

3. **Large chunks (> 70 words) with < 6% difference**: Accept reformatted
   - Minor improvements in large sections are acceptable

4. **Otherwise**: Use original (safe fallback)

### Fuzzy Word Matching

Automatically accepts:
- **Plural variations**: parent→parents, box→boxes, baby→babies
- **Sound-alikes**: their→there, your→you're, to→too, then→than

### Error Logging

If issues are found, creates `<output>.errors.txt`:
```
CHUNK 18: Dr. Williams
--------------------------------------------------------------------------------
Rule Applied: Word delta ≤ 1
Original word count: 52
Reformatted word count: 51
Delta: 1
Action: Using REFORMATTED (acceptable)

Details:
1 word(s) differ
  Position 31: 'uh' vs 'removed'
```

## Progress Status Updates

Status messages go to STDERR (separate from logs):
```bash
# See only status (hide logs)
./transcript_reformatter.py file.txt > /dev/null

# See only logs (hide status)
./transcript_reformatter.py file.txt 2>/dev/null

# Save status to file
./transcript_reformatter.py file.txt 2> progress.log
```

## Troubleshooting

### "API key not found in configuration file"
- Make sure `transcript_reformatter.conf` exists
- Check that the `api_key` line is uncommented and has your actual key

### "Configuration file not found"
- The script looks for `transcript_reformatter.conf` in:
  1. Same directory as the script
  2. Current working directory
- Or specify path with `-c` option

### "Error initializing OpenAI client"
- Verify your API key is correct
- Check that you have credits in your OpenAI account
- Ensure you've installed the openai package

### Response seems incomplete
- Increase `max_tokens` in the config file
- Increase `max_continuations` if hitting the limit
- Use `-vv` to see what's happening

### Sanity check warnings
- The flexible system may report acceptable variations
- Check the error log to see what changed
- Fuzzy matching accepts plural and sound-alike changes
- Original text is used for problematic chunks automatically

### Timestamps not appearing
- Use `--timestamps` flag
- Verify input has timestamps (e.g., DaVinci Resolve export)
- Check if transcript has speaker structure

### Wrong timestamp offset
- By default, DaVinci timelines are auto-adjusted (-1 hour)
- Use `--disable-timestamp-adjustment` to keep original times
- Adjustment only applies if first timestamp is 01:00:xx to 01:05:xx

## API Costs

Approximate costs (as of October 2024):
- **GPT-4o**: $2.50 / 1M input tokens, $10.00 / 1M output tokens
- **GPT-4o-mini**: $0.15 / 1M input tokens, $0.60 / 1M output tokens

A typical 10-minute interview transcript (~2000 words = ~2700 tokens) costs:
- GPT-4o: ~$0.03-0.05 per transcript
- GPT-4o-mini: ~$0.002-0.003 per transcript

## Documentation

Additional documentation available:
- `FLEXIBLE_SANITY_CHECK_GUIDE.md` - Detailed sanity check rules
- `FUZZY_MATCHING_FEATURE.md` - Plural and sound-alike matching
- `PARAGRAPH_TIMESTAMPS_FEATURE.md` - Paragraph-level timestamp system
- `DAVINCI_TIMESTAMP_ADJUSTMENT.md` - Auto-adjustment for DaVinci timelines
- `STATUS_REPORTING_FEATURE.md` - Progress update system

## License

This script is provided as-is for personal and commercial use.

## Support

For issues or questions:
1. Check the Troubleshooting section
2. Run with `-vv` to see detailed logs
3. Check the error log file if created
4. Verify your OpenAI API key and credits

## Tips

- **Start with smaller files** to test your setup
- **Use `-v` or `-vv`** to understand what's happening
- **Keep backups** of original transcripts
- **Use `--timestamps`** for video editing reference
- **Check error logs** to understand sanity check decisions
- **Monitor API costs** in your OpenAI dashboard
- **Adjust thresholds** in script if default rules don't fit your needs
