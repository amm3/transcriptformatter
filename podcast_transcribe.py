#!/usr/bin/env python3
"""
Podcast transcription pipeline: audio file -> final reformatted transcript.

  1. Transcribe in DaVinci Resolve (or reuse the clip's existing transcription)
  2. Ask OpenAI (with web search) to name unlabeled speakers ("Speaker 1517")
  3. Confirm each name, then write the names back into Resolve
  4. Export the Resolve-format transcript
  5. Reformat it with transcript_reformatter to the final location

Arguments can be audio files or directories. A directory is searched
recursively for audio files that have no transcript yet (no <episode>.txt or
<episode>.md next to them).

With more than one episode, the episodes are pipelined: Resolve transcribes one
episode at a time on the main thread, while speaker identification and
reformatting of earlier episodes run in background threads (-j/--jobs). Batch
runs never prompt; they behave as with --yes.

Scratch files go in a temporary directory that is removed at the end. Two
working files are kept next to the audio file (unless --no-sidecars):

  <episode>.resolve.txt    Resolve-format transcript with timecodes and speakers
  <episode>.speakers.json  speaker identification notes: suggestions, evidence,
                           what was accepted, and whether the Resolve write worked

A rerun reuses the decisions in <episode>.speakers.json instead of calling
OpenAI again (--redo-speakers to ignore them).

Each piece still runs on its own: resolve_transcribe.py, speaker_id.py and
transcript_reformatter.py. This script only wires them together.
"""

import sys
import os
import argparse
import collections
import concurrent.futures
import configparser
import contextlib
import copy
import json
import logging
import queue
import shutil
import tempfile
import threading
import time
import traceback

import transcript_reformatter as rf
import speaker_id
from transcript_reformatter import log_fatal

DEFAULT_TIME_FORMAT = rf.DEFAULT_TIME_FORMAT
LOGGING_FORMAT = rf.LOGGING_FORMAT

DEFAULT_RESOLVE_TRANSCRIBE_DIR = "~/dev/resolve_transcribe"
DEFAULT_MIN_CONFIDENCE = 0.8
DEFAULT_JOBS = 2

SIDECAR_TRANSCRIPT = 'resolve.txt'
SIDECAR_SPEAKERS = 'speakers.json'
SPEAKERS_VERSION = 1

MEDIA_EXTENSIONS = {
    '.mp3', '.wav', '.m4a', '.mp4', '.mkv', '.avi', '.mov',
    '.flac', '.ogg', '.wma', '.aac', '.webm', '.m4v', '.opus',
}
TRANSCRIPT_EXTENSIONS = ('.txt', '.md')

MAX_TAG_NAME = 40


class EpisodeError(Exception):
    """A failure that ends one episode but not the batch"""


class Episode:
    def __init__(self, audio_file, output_file, index=1, total=1):
        self.audio_file = audio_file
        self.output_file = output_file
        self.index = index
        self.base_name = os.path.splitext(os.path.basename(audio_file))[0]
        self.speakers_file = speaker_id.sidecar_path(audio_file, SIDECAR_SPEAKERS)
        self.transcript_sidecar = speaker_id.sidecar_path(audio_file, SIDECAR_TRANSCRIPT)
        name = self.base_name if len(self.base_name) <= MAX_TAG_NAME \
            else self.base_name[:MAX_TAG_NAME - 3] + '...'
        self.tag = f"[{index}/{total} {name}]" if total > 1 else ''

        self.state = 'pending'   # pending -> running -> done | failed
        self.error = None
        self.work_dir = None
        self.keep_work = False

        # Passed between stages
        self.item = None
        self.transcription = None
        self.mapping = {}
        self.still_unlabeled = []
        self.notes = None
        self.resolve_write_failed = False
        self.intermediate = None


class Context:
    """Everything the stages share: options, config and the Resolve session"""
    def __init__(self, args, openai_config, pipeline, rt, sidecars, min_confidence, auto_yes, batch):
        self.args = args
        self.openai_config = openai_config
        self.pipeline = pipeline
        self.rt = rt
        self.sidecars = sidecars
        self.min_confidence = min_confidence
        self.auto_yes = auto_yes
        self.batch = batch
        self.resolve = None
        self.project = None
        self.media_pool = None
        # Names accepted so far in this run, by Resolve label. Resolve's 'Speaker NNNN'
        # labels are project-wide, so a label means the same voice in every episode.
        self.known_speakers = {}   # label -> {'name': ..., 'source': audio file name}
        self.known_lock = threading.Lock()
        self.resolve_lost = None   # the episode Resolve stopped responding on, if it did


def main():
    parser = argparse.ArgumentParser(
        description='Transcribe podcasts in DaVinci Resolve, identify unlabeled speakers with AI, '
                    'write the names back to Resolve, and reformat the transcripts',
        epilog='Examples:\n'
               '  podcast_transcribe.py "/Volumes/media/Podcasts/Show/episode.mp3"\n'
               '  podcast_transcribe.py --list /Volumes/media/Podcasts\n'
               '  podcast_transcribe.py -j 3 /Volumes/media/Podcasts',
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('paths', nargs='+', metavar='PATH',
                        help="Podcast audio file, or a directory to search recursively for audio "
                             "files that have no transcript yet")
    parser.add_argument('-o', '--output', default=None,
                        help="Final transcript path (default: next to the audio file, with a .txt extension); "
                             "only with a single audio file")
    parser.add_argument('-c', '--config', default=None, help="Configuration file path")
    parser.add_argument('-f', '--force', action='store_true',
                        help="Overwrite the final transcript of an audio file given by name. "
                             "Directory searches still only pick episodes without a transcript")
    parser.add_argument('--list', action='store_true',
                        help="Print the audio files that would be processed, then exit")
    parser.add_argument('-j', '--jobs', type=int, default=DEFAULT_JOBS,
                        help=f"Background workers for speaker identification and reformatting when "
                             f"processing several episodes (default: {DEFAULT_JOBS}). Resolve always "
                             f"transcribes one episode at a time")
    parser.add_argument('--work-dir', default=None,
                        help="Use this directory for scratch files and keep it; with several episodes, "
                             "each gets a subdirectory (default: a temporary directory, removed at the end)")
    parser.add_argument('--keep-work', action='store_true',
                        help="Keep the temporary scratch directory and print its path")
    parser.add_argument('--no-sidecars', action='store_true',
                        help=f"Don't save <episode>.{SIDECAR_TRANSCRIPT} and <episode>.{SIDECAR_SPEAKERS} "
                             "next to the audio file")

    sid = parser.add_argument_group('speaker identification')
    sid.add_argument('-y', '--yes', action='store_true',
                     help="Don't prompt: accept suggestions at or above --min-confidence, skip the rest "
                          "(always on with several episodes)")
    sid.add_argument('--min-confidence', type=float, default=None,
                     help=f"Confidence needed to auto-accept with --yes (default: config or {DEFAULT_MIN_CONFIDENCE})")
    sid.add_argument('--skip-speaker-id', action='store_true', help="Don't run AI speaker identification")
    sid.add_argument('--redo-speakers', action='store_true',
                     help=f"Ignore decisions saved in <episode>.{SIDECAR_SPEAKERS} and identify speakers again")
    sid.add_argument('--no-apply', action='store_true',
                     help="Use accepted names in the exported transcript only; don't write them to Resolve")

    res = parser.add_argument_group('Resolve (passed to resolve_transcribe)')
    res.add_argument('--database', default=None, help="Resolve database name")
    res.add_argument('--project-name', default=None, help="Resolve project name")

    fmt = parser.add_argument_group('reformatting (passed to transcript_reformatter)')
    fmt.add_argument('--timestamps', action='store_true', help="Include timestamps in output")
    fmt.add_argument('--disable-timestamp-adjustment', action='store_true',
                     help="Disable automatic 1-hour subtraction for Resolve timestamps")
    fmt.add_argument('--skip-sanity-check', action='store_true', help="Skip word comparison sanity check")
    fmt.add_argument('--save-failed', action='store_true', help="Save output even if sanity check fails")

    parser.add_argument('-v', action='store_true', default=False, help="Print extra info")
    parser.add_argument('-vv', action='store_true', default=False, help="Print (more) extra info")
    args = parser.parse_args()

    if args.vv:
        level = logging.DEBUG
    elif args.v:
        level = logging.INFO
    else:
        level = logging.WARNING
    logging.basicConfig(format=LOGGING_FORMAT, datefmt=DEFAULT_TIME_FORMAT, level=level)

    if args.jobs < 1:
        parser.error("-j/--jobs must be at least 1")
    if args.output and (len(args.paths) != 1 or os.path.isdir(os.path.expanduser(args.paths[0]))):
        parser.error("-o/--output needs exactly one audio file")

    ######################################
    # Find the episodes
    ######################################
    audio_files, skipped = discover(args.paths, args.force, args.output)

    if args.list:
        for path in audio_files:
            print(path)
        for path, reason in skipped:
            write_status(f"Skipping {path}: {reason}")
        write_status(f"{len(audio_files)} episode(s) to transcribe")
        return 0

    for path, reason in skipped:
        write_out(f"Skipping {path}: {reason}")
    if not audio_files:
        write_out("Nothing to transcribe")
        return 0

    ######################################
    # Pre-flight: everything that can fail cheaply, before Resolve or the API
    ######################################
    config_file = find_config_file(args.config)
    openai_config = rf.load_config(config_file)
    if not openai_config.get('api_key'):
        log_fatal("API key not found in configuration file")
    pipeline = load_pipeline_config(config_file)
    rt = import_resolve_transcribe(pipeline['resolve_transcribe_dir'])

    total = len(audio_files)
    batch = total > 1
    min_confidence = args.min_confidence if args.min_confidence is not None else pipeline['min_confidence']
    ctx = Context(args, openai_config, pipeline, rt,
                  sidecars=pipeline['sidecars'] and not args.no_sidecars,
                  min_confidence=min_confidence,
                  auto_yes=args.yes or batch,
                  batch=batch)

    episodes = []
    for i, audio_file in enumerate(audio_files, 1):
        output_file = os.path.abspath(os.path.expanduser(args.output)) if args.output \
            else os.path.splitext(audio_file)[0] + '.txt'
        episodes.append(Episode(audio_file, output_file, i, total))

    if batch:
        write_out(f"{total} episodes to transcribe, {args.jobs} background worker(s)")
        if not args.yes and not args.skip_speaker_id:
            write_out(f"Not prompting for speaker names with several episodes: suggestions at or above "
                      f"confidence {min_confidence} are accepted (as with --yes)")
    else:
        # Fail before connecting to Resolve, as a single run always has
        try:
            check_episode(ctx, episodes[0])
        except EpisodeError as e:
            log_fatal(str(e))

    ######################################
    # Connect to Resolve once for the whole run
    ######################################
    write_status("Connecting to DaVinci Resolve...")
    ctx.resolve = rt.connect_to_resolve()
    if not ctx.resolve:
        log_fatal("Failed to connect to DaVinci Resolve. Is it running?")
    ctx.project, ctx.media_pool = rt.setup_transcription_project(
        ctx.resolve,
        args.project_name or rt.TRANSCRIPTION_PROJECT_NAME,
        args.database or rt.DEFAULT_DATABASE_NAME
    )
    if not ctx.project or not ctx.media_pool:
        log_fatal("Failed to set up the Resolve transcription project")

    if batch:
        return run_batch(ctx, episodes, skipped)
    return run_single(ctx, episodes[0])


##############################################################################
# Finding episodes
##############################################################################

def existing_transcript(audio_file):
    """Path of a transcript next to the audio file (<episode>.txt or .md), or None"""
    base = os.path.splitext(audio_file)[0]
    for ext in TRANSCRIPT_EXTENSIONS:
        if os.path.isfile(base + ext):
            return base + ext
    return None


def discover(paths, force=False, output=None):
    """
    Audio files to process from file and directory arguments.
    Directories are searched recursively for audio files with no transcript,
    skipping hidden files and directories (including macOS '._' files).
    Returns: ([absolute audio paths], [(path, reason skipped)])
    """
    found = []
    skipped = []
    seen = set()

    def add(path):
        key = os.path.realpath(path)
        if key not in seen:
            seen.add(key)
            found.append(path)

    for arg in paths:
        path = os.path.abspath(os.path.expanduser(arg))
        if os.path.isdir(path):
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
                for name in sorted(filenames):
                    if name.startswith('.'):
                        continue
                    if os.path.splitext(name)[1].lower() not in MEDIA_EXTENSIONS:
                        continue
                    candidate = os.path.join(dirpath, name)
                    if existing_transcript(candidate):
                        log_debug(f"Has a transcript: {candidate}")
                        continue
                    add(candidate)
        elif os.path.isfile(path):
            transcript = os.path.abspath(os.path.expanduser(output)) if output else existing_transcript(path)
            if transcript and os.path.exists(transcript) and not force:
                skipped.append((path, f"transcript exists: {transcript} (use -f/--force to overwrite)"))
            else:
                add(path)
        else:
            log_fatal(f"Not found: {arg}")
    return found, skipped


##############################################################################
# Running episodes
##############################################################################

def run_single(ctx, ep):
    """One episode, every stage on the main thread (so prompts work)"""
    try:
        for stage, uses_resolve in STAGES:
            if not run_stage(stage, ctx, ep, uses_resolve):
                break
    finally:
        cleanup_work_dir(ep)
    if ctx.resolve_lost:
        write_out("Restart Resolve and run the same command again" +
                  (" (the speaker names are saved and will be reused)" if ep.notes and ctx.sidecars else ""))
    return 0 if ep.state == 'done' else 1


def run_batch(ctx, episodes, skipped):
    """
    Pipeline several episodes. The main thread makes every Resolve call:
    transcribing (one episode at a time) and the short write-back/export.
    Speaker identification and reformatting run in a thread pool. Finished
    speaker identification is exported before the next transcription starts,
    and at most jobs + 1 episodes are in progress at once.
    If Resolve stops responding, no new episodes start; work already in the
    background finishes, and the rest are left for a rerun.
    """
    events = queue.Queue()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=ctx.args.jobs, thread_name_prefix='episode')
    pending = collections.deque(episodes)
    in_flight = []
    lookahead = ctx.args.jobs + 1

    def submit(kind, stage, ep):
        future = pool.submit(run_stage, stage, ctx, ep)
        future.add_done_callback(lambda f: events.put((kind, ep, f)))

    def finish(ep):
        cleanup_work_dir(ep)
        in_flight.remove(ep)

    try:
        while (pending and not ctx.resolve_lost) or in_flight:
            try:
                kind, ep, future = events.get_nowait()
            except queue.Empty:
                if pending and not ctx.resolve_lost and len(in_flight) < lookahead:
                    ep = pending.popleft()
                    in_flight.append(ep)
                    if run_stage(prepare_stage, ctx, ep) and \
                            run_stage(transcribe_stage, ctx, ep, uses_resolve=True):
                        submit('speakers', speaker_stage, ep)
                    else:
                        finish(ep)
                    continue
                kind, ep, future = events.get()

            ok = future.exception() is None and future.result()
            if kind == 'speakers' and ok and ctx.resolve_lost:
                ep.state = 'stopped'
                ep.error = "not exported: Resolve stopped responding before this episode's turn"
                finish(ep)
                continue
            if kind == 'speakers' and ok and run_stage(export_stage, ctx, ep, uses_resolve=True):
                ep.transcription = None  # exported; no need to hold it any longer
                submit('reformat', reformat_stage, ep)
            else:
                if not ok and ep.state != 'failed':
                    ep.state = 'failed'
                    ep.error = f"{type(future.exception()).__name__}: {future.exception()}"
                finish(ep)
    except KeyboardInterrupt:
        write_status("Interrupted: stopping (a transcription already started in Resolve keeps running there)")
        pool.shutdown(wait=False, cancel_futures=True)
        for ep in in_flight:
            if ep.state not in ('done', 'failed'):
                ep.state = 'interrupted'
            cleanup_work_dir(ep)
        print_batch_summary(ctx, episodes, skipped)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(130)  # don't wait for OpenAI calls still running in the pool

    pool.shutdown(wait=True)
    print_batch_summary(ctx, episodes, skipped)
    return 0 if all(ep.state == 'done' for ep in episodes) else 1


RESOLVE_GONE = "Resolve stopped responding (crashed or quit?)"


def resolve_alive(ctx):
    """
    True if the Resolve connection still answers. Once Resolve crashes or quits,
    calls on its objects fail ("'NoneType' object is not callable") or return None.
    """
    try:
        return bool(ctx.project.GetName())
    except Exception:
        return False


def run_stage(stage, ctx, ep, uses_resolve=False):
    """
    Run one stage for an episode. Returns True on success; on failure records
    ep.error and returns False. For a stage that calls Resolve (uses_resolve),
    a failure caused by Resolve going away is reported as such and recorded in
    ctx.resolve_lost.
    """
    with episode_tag(ep):
        gone = False
        try:
            if uses_resolve and not resolve_alive(ctx):
                gone = True
                raise EpisodeError(RESOLVE_GONE)
            stage(ctx, ep)
            return True
        except EpisodeError as e:
            ep.error = str(e)
        except SystemExit:
            # transcript_reformatter calls sys.exit() on some errors, after logging them
            ep.error = f"{stage.__name__} stopped on a fatal error (see the log above)"
        except Exception as e:
            ep.error = f"{type(e).__name__}: {e}"
            log_debug(traceback.format_exc())
        if uses_resolve and not gone and not resolve_alive(ctx):
            gone = True
            ep.error = f"{RESOLVE_GONE}: {ep.error}"
        if gone and ctx.resolve_lost is None:
            ctx.resolve_lost = ep
        ep.state = 'failed'
        log_error(f"Failed: {ep.error}")
        return False


def print_batch_summary(ctx, episodes, skipped):
    counts = collections.Counter(ep.state for ep in episodes)
    parts = [f"{counts['done']} done", f"{counts['failed']} failed"]
    if counts['stopped']:
        parts.append(f"{counts['stopped']} stopped before export")
    if skipped:
        parts.append(f"{len(skipped)} skipped")
    if counts['interrupted']:
        parts.append(f"{counts['interrupted']} interrupted")
    if counts['pending']:
        parts.append(f"{counts['pending']} not started")
    write_out("")
    write_out("Batch finished: " + ', '.join(parts))
    for ep in episodes:
        if ep.state in ('failed', 'stopped'):
            write_out(f"  {ep.state.upper()} {ep.audio_file}: {ep.error}")
    if ctx.resolve_lost:
        write_out("")
        write_out(f"{RESOLVE_GONE} while working on {ctx.resolve_lost.audio_file}")
        write_out("Restart Resolve and run the same command again: episodes still without a transcript "
                  "are picked up, and saved speaker names are reused")


##############################################################################
# Stages: prepare, transcribe and export make Resolve calls and run on the
# main thread; speakers and reformat can run in background threads
##############################################################################

def check_episode(ctx, ep):
    """Per-episode checks that need no Resolve or API call"""
    if not os.path.isfile(ep.audio_file):
        raise EpisodeError(f"Audio file not found: {ep.audio_file}")
    if os.path.exists(ep.output_file) and not ctx.args.force:
        raise EpisodeError(f"Output file already exists: {ep.output_file} (use -f/--force to overwrite)")
    if ctx.sidecars and not os.access(os.path.dirname(ep.audio_file), os.W_OK):
        raise EpisodeError(f"Can't write sidecar files next to the audio in {os.path.dirname(ep.audio_file)} "
                           "(use --no-sidecars to skip them)")


def prepare_stage(ctx, ep):
    ep.state = 'running'
    check_episode(ctx, ep)
    if ctx.args.work_dir:
        ep.work_dir = os.path.abspath(os.path.expanduser(ctx.args.work_dir))
        if ctx.batch:
            ep.work_dir = os.path.join(ep.work_dir, f"{ep.index:03d}-{ep.base_name}")
        os.makedirs(ep.work_dir, exist_ok=True)
        ep.keep_work = True
    else:
        ep.work_dir = tempfile.mkdtemp(prefix='podcast_transcribe-')
        ep.keep_work = ctx.args.keep_work
    log_debug(f"Work directory: {ep.work_dir}")


def transcribe_stage(ctx, ep):
    """1. Transcribe (or reuse) in Resolve"""
    write_status(f"Transcribing (or reusing existing transcription): {os.path.basename(ep.audio_file)}")
    item, transcription, error = ctx.rt.ensure_transcribed(ctx.resolve, ctx.project, ctx.media_pool, ep.audio_file)
    if error:
        raise EpisodeError(error)
    if not isinstance(transcription, dict) or not transcription.get('segments'):
        raise EpisodeError(no_transcription_reason(ctx))
    ep.item, ep.transcription = item, transcription


def no_transcription_reason(ctx):
    """Why there is no transcription: an old Resolve, or something else"""
    try:
        version = ctx.resolve.GetVersion() or []
        if [int(v) for v in version[:2]] < [21, 1]:
            return (f"Resolve {'.'.join(str(v) for v in version[:3])} has no GetTranscription(); "
                    "this pipeline needs Resolve Studio 21.1+")
    except Exception:
        pass
    return "Resolve returned no transcription for this clip"


def speaker_stage(ctx, ep):
    """2-3. Identify and confirm speaker names (no Resolve calls)"""
    if ctx.args.skip_speaker_id:
        return
    previous = None
    if ctx.sidecars and not ctx.args.redo_speakers:
        previous = load_speaker_notes(ep.speakers_file)
    with ctx.known_lock:
        known = dict(ctx.known_speakers)
    ep.mapping, ep.still_unlabeled, ep.notes = identify_and_confirm(
        ep.transcription, ep.audio_file, ctx.openai_config, ctx.pipeline, ctx.rt,
        auto_yes=ctx.auto_yes, min_confidence=ctx.min_confidence, previous=previous, known=known
    )
    # Share this episode's names with the episodes after it. The first name wins.
    # Speakerless segments (label None) aren't one voice, so they're never shared.
    with ctx.known_lock:
        for label, name in ep.mapping.items():
            if label is not None:
                ctx.known_speakers.setdefault(label, {'name': name, 'source': os.path.basename(ep.audio_file)})
    # Save the decisions before touching Resolve, so they survive a failure there
    if ctx.sidecars and ep.notes:
        ep.notes['resolve_write'] = 'pending' if ep.mapping and not ctx.args.no_apply else 'not attempted'
        save_speaker_notes(ep.speakers_file, ep.notes)


def export_stage(ctx, ep):
    """3. Write names to Resolve; 4. export the Resolve-format transcript"""
    rt = ctx.rt
    transcription = ep.transcription
    if ep.mapping:
        if ctx.args.no_apply:
            log_info("--no-apply: renaming speakers in the exported transcript only")
            transcription = apply_mapping(transcription, ep.mapping)
            resolve_write = 'skipped (--no-apply)'
        else:
            write_status("Writing speaker names to Resolve...")
            backup = os.path.join(ep.work_dir, f"{ep.base_name}.transcription-backup.json")
            changed, error = rt.relabel_speakers(ep.item, ep.mapping, backup_file=backup)
            if error:
                # Keep the confirmed names: apply them to the export instead
                ep.resolve_write_failed = True
                ep.keep_work = True  # holds the backup of the original transcription
                resolve_write = f"failed: {error}"
                log_warning(f"Failed to write speaker names to Resolve: {error}")
                log_warning("Applying the names to the exported transcript only; rename them in the "
                            "Resolve UI if you want Resolve to learn these voices")
                transcription = apply_mapping(transcription, ep.mapping)
            else:
                resolve_write = 'ok'
                write_out(f"Renamed {changed} segments in Resolve")
                transcription = rt.get_transcription(ep.item)
        if ctx.sidecars and ep.notes:
            ep.notes['resolve_write'] = resolve_write
            save_speaker_notes(ep.speakers_file, ep.notes)

    ep.intermediate = rt.export_transcription(ctx.project, ep.item, transcription, ep.audio_file,
                                              ep.work_dir, ep.base_name, 'txt')
    if not ep.intermediate:
        raise EpisodeError("Failed to export the Resolve transcript")
    if ctx.sidecars:
        # Saved before reformatting so a reformat failure doesn't lose it
        with open(ep.intermediate, 'r', encoding='utf-8') as f:
            write_atomic(ep.transcript_sidecar, f.read())
        write_out(f"Resolve transcript: {ep.transcript_sidecar}")
    else:
        write_out(f"Resolve transcript: {ep.intermediate}")


def reformat_stage(ctx, ep):
    """5. Reformat to the final location (no Resolve calls)"""
    args = ctx.args
    ok = rf.process_transcript(
        ep.intermediate, ep.output_file, ctx.openai_config,
        skip_sanity_check=args.skip_sanity_check,
        save_failed=args.save_failed,
        include_timestamps=args.timestamps,
        disable_timestamp_adjustment=args.disable_timestamp_adjustment,
        force=True  # existence was checked in check_episode()
    )
    if not ok:
        raise EpisodeError("Reformatting failed")
    ep.state = 'done'

    if not ctx.batch:
        write_out("")
    write_out(f"Done: {ep.output_file}")
    if ctx.sidecars and ep.notes:
        write_out(f"Speaker notes: {ep.speakers_file}")
    if ep.resolve_write_failed:
        write_out("  Names applied to the transcript only (Resolve write failed)")
    for old, new in ep.mapping.items():
        write_out(f"  {old or '(no speaker)'} -> {new}")
    if ep.still_unlabeled:
        write_out("  Still unlabeled: " + ', '.join(label or '(no speaker)' for label in ep.still_unlabeled))


# (stage, makes Resolve calls)
STAGES = (
    (prepare_stage, False),
    (transcribe_stage, True),
    (speaker_stage, False),
    (export_stage, True),
    (reformat_stage, False),
)


def cleanup_work_dir(ep):
    if not ep.work_dir:
        return
    with episode_tag(ep):
        if ep.keep_work:
            write_out(f"Work files kept in: {ep.work_dir}")
        else:
            shutil.rmtree(ep.work_dir, ignore_errors=True)
    ep.work_dir = None


##############################################################################
# Speaker identification
##############################################################################

def identify_and_confirm(transcription, audio_file, openai_config, pipeline, rt, auto_yes, min_confidence,
                         previous=None, known=None):
    """
    Find unlabeled speakers, reuse decisions from a previous run where there are
    any, then names that earlier episodes in this run gave the same labels
    (known: {label: {'name', 'source'}}), ask OpenAI about the rest, and
    confirm each name.
    Returns: (mapping {label: name}, [labels left unlabeled], notes dict or None)
    notes is None when there was nothing to decide.
    With auto_yes it never reads stdin, so it is safe to run in a background thread.
    """
    # Drop Resolve's '(...)' silence markers so the model sees clean text
    segments = []
    for seg in transcription.get('segments') or []:
        text = rt.clean_text(seg.get('text'))
        if text:
            segments.append({'start': seg.get('start'), 'end': seg.get('end'),
                             'speaker': seg.get('speaker'), 'text': text})

    unlabeled = speaker_id.find_unlabeled(segments)
    if not unlabeled:
        write_out("All speakers are labeled")
        return {}, [], None

    show_name, episode_title, description = speaker_id.episode_info(audio_file)
    now = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    notes = {
        'version': SPEAKERS_VERSION,
        'created': now,
        'updated': now,
        'audio_file': os.path.basename(audio_file),
        'show': show_name,
        'episode_title': episode_title,
        'has_description': bool(description),
        'model': None,
        'min_confidence': min_confidence,
        'speakers': {},
        'resolve_write': None,
    }

    mapping = {}
    still_unlabeled = []

    # Reuse decisions from an earlier run (same clip, so the same Resolve labels)
    prior = (previous or {}).get('speakers') or {}
    reused = [label for label in unlabeled if speaker_id.label_key(label) in prior]
    if reused:
        notes['created'] = previous.get('created') or now
        notes['model'] = previous.get('model')
        write_out(f"Reusing earlier speaker decisions for: " + ', '.join(
            speaker_id.label_key(label) for label in reused))
        for label in reused:
            entry = dict(prior[speaker_id.label_key(label)])
            entry['segments'] = len(unlabeled[label])
            notes['speakers'][speaker_id.label_key(label)] = entry
            if entry.get('name') and entry['name'] != label:
                mapping[label] = entry['name']
            else:
                still_unlabeled.append(label)

    # Names given to the same Resolve labels by earlier episodes in this run
    known = known or {}
    shared = [label for label in unlabeled
              if label not in reused and label is not None and label in known]
    if shared:
        write_out("Using names from earlier episodes in this run: " + ', '.join(
            f"{label} -> {known[label]['name']}" for label in shared))
        for label in shared:
            notes['speakers'][speaker_id.label_key(label)] = {
                'segments': len(unlabeled[label]),
                'suggestion': None,
                'confidence': None,
                'evidence': None,
                'name': known[label]['name'],
                'decision': 'batch-reused',
                'source': known[label]['source'],
            }
            mapping[label] = known[label]['name']

    todo = {label: idx for label, idx in unlabeled.items() if label not in reused and label not in shared}
    if not todo:
        return mapping, still_unlabeled, notes

    write_out(f"Unlabeled speakers: " + ', '.join(
        f"{speaker_id.label_key(label)} ({len(idx)} segments)" for label, idx in todo.items()))

    interactive = not auto_yes and sys.stdin.isatty()
    if not auto_yes and not interactive:
        log_warning("stdin is not a terminal and --yes was not given; leaving speakers unlabeled")
        return mapping, still_unlabeled + list(todo), (notes if notes['speakers'] else None)

    # Reused names count as named speakers, so the model only sees what's left
    if mapping:
        for seg in segments:
            label = speaker_id.normalize_label(seg.get('speaker'))
            if label in mapping:
                seg['speaker'] = mapping[label]

    model = pipeline['speaker_id_model'] or speaker_id.DEFAULT_MODEL
    notes['model'] = model
    write_status(f"Asking {model} to identify {len(todo)} speaker(s)...")
    try:
        suggestions = speaker_id.identify_speakers(
            segments, show_name, episode_title, openai_config['api_key'], model,
            episode_description=description)
    except Exception as e:
        log_error(f"Speaker identification failed: {e}")
        suggestions = {}

    # Most-heard speakers first
    for label, indices in sorted(todo.items(), key=lambda kv: -len(kv[1])):
        suggestion = suggestions.get(label) or {}
        suggested = suggestion.get('name')
        confidence = float(suggestion.get('confidence') or 0.0)
        evidence = suggestion.get('evidence')

        if interactive:
            name, decision = prompt_for_name(label, indices, segments, suggested, confidence,
                                             evidence, min_confidence)
        elif suggested and confidence >= min_confidence:
            name, decision = suggested, 'auto-accepted'
        else:
            log_info(f"{speaker_id.label_key(label)}: not auto-accepted "
                     f"({suggested or 'no suggestion'}, confidence {confidence:.2f})")
            name, decision = None, 'auto-skipped'

        notes['speakers'][speaker_id.label_key(label)] = {
            'segments': len(indices),
            'suggestion': suggested,
            'confidence': confidence,
            'evidence': evidence or None,
            'name': name if name and name != label else None,
            'decision': decision,
        }
        if name and name != label:
            mapping[label] = name
        else:
            still_unlabeled.append(label)

    return mapping, still_unlabeled, notes


def prompt_for_name(label, indices, segments, name, confidence, evidence, min_confidence):
    """
    Show a suggestion and ask the user to accept, edit or skip it.
    Returns (name or None, decision) where decision is 'accepted', 'edited' or 'skipped'.
    """
    print("", file=sys.stderr)
    print(f"{label or '(no speaker)'}  ({len(indices)} segments)", file=sys.stderr)
    if name:
        print(f"  Suggested: {name}  [confidence {confidence:.2f}]", file=sys.stderr)
    else:
        print("  Suggested: (none)", file=sys.stderr)
    if evidence:
        print(f"  Evidence:  {evidence}", file=sys.stderr)
    for i in indices[:2]:
        text = segments[i]['text']
        print(f"  Sample:    \"{text[:150]}{'...' if len(text) > 150 else ''}\"", file=sys.stderr)

    default = 'a' if name and confidence >= min_confidence else 's'
    choices = '[a]ccept / [e]dit / [s]kip' if name else '[e]dit / [s]kip'
    while True:
        try:
            answer = input(f"  {choices} (default {default}): ").strip().lower() or default
        except EOFError:
            return None, 'skipped'
        if answer.startswith('a') and name:
            return name, 'accepted'
        if answer.startswith('s'):
            return None, 'skipped'
        if answer.startswith('e'):
            try:
                edited = input("  Name: ").strip()
            except EOFError:
                return None, 'skipped'
            return (edited, 'edited') if edited else (None, 'skipped')


def apply_mapping(transcription, mapping):
    """Return a copy of a GetTranscription() dict with speakers renamed (no Resolve write)"""
    result = copy.deepcopy(transcription)
    for seg in result.get('segments') or []:
        old = (seg.get('speaker') or '').strip() or None
        if old in mapping:
            seg['speaker'] = mapping[old]
    return result


##############################################################################
# Sidecar files
##############################################################################

def write_atomic(path, text):
    """Write text to path via a hidden temp file in the same directory, then rename"""
    directory, name = os.path.split(path)
    tmp = os.path.join(directory, f".{name}.tmp")
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def load_speaker_notes(path):
    """Speaker notes from an earlier run, or None if missing or unreadable"""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            notes = json.load(f)
    except (OSError, ValueError) as e:
        log_warning(f"Ignoring unreadable speaker notes {path}: {e}")
        return None
    if not isinstance(notes, dict) or not isinstance(notes.get('speakers'), dict):
        log_warning(f"Ignoring speaker notes in an unexpected format: {path}")
        return None
    log_info(f"Loaded speaker notes: {path}")
    return notes


def save_speaker_notes(path, notes):
    notes['updated'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    try:
        write_atomic(path, json.dumps(notes, indent=2, ensure_ascii=False) + '\n')
    except OSError as e:
        log_warning(f"Could not save speaker notes to {path}: {e}")


##############################################################################
# Config
##############################################################################

def find_config_file(config_path=None):
    """Locate transcript_reformatter.conf the same way transcript_reformatter does"""
    if config_path:
        if not os.path.exists(config_path):
            log_fatal(f"Specified config file not found: {config_path}")
        return config_path
    for directory in (os.path.dirname(os.path.abspath(__file__)), os.getcwd()):
        candidate = os.path.join(directory, rf.DEFAULT_CONFIG_FILE)
        if os.path.exists(candidate):
            return candidate
    log_fatal(f"Configuration file not found. Expected: {rf.DEFAULT_CONFIG_FILE}")


def load_pipeline_config(config_file):
    """Read the optional [pipeline] section"""
    parser = configparser.ConfigParser()
    parser.read(config_file)
    return {
        'resolve_transcribe_dir': parser.get('pipeline', 'resolve_transcribe_dir', fallback=DEFAULT_RESOLVE_TRANSCRIBE_DIR),
        'speaker_id_model': parser.get('pipeline', 'speaker_id_model', fallback=None),
        'min_confidence': parser.getfloat('pipeline', 'min_confidence', fallback=DEFAULT_MIN_CONFIDENCE),
        'sidecars': parser.getboolean('pipeline', 'sidecars', fallback=True),
    }


def import_resolve_transcribe(directory):
    """Import resolve_transcribe.py from its own repo"""
    directory = os.path.expanduser(directory)
    if not os.path.isfile(os.path.join(directory, 'resolve_transcribe.py')):
        log_fatal(f"resolve_transcribe.py not found in {directory} (set [pipeline] resolve_transcribe_dir)")
    sys.path.insert(0, directory)
    try:
        import resolve_transcribe
    except ImportError as e:
        log_fatal(f"Could not import resolve_transcribe: {e}")
    for name in ('ensure_transcribed', 'relabel_speakers'):
        if not hasattr(resolve_transcribe, name):
            log_fatal(f"resolve_transcribe.py in {directory} is too old (missing {name}())")
    return resolve_transcribe


##############################################################################
# Output and logging. Messages from a stage are prefixed with the episode's
# tag ("[2/7 episode name]") in batch runs, so interleaved lines can be told
# apart. Each line goes out in a single write so threads don't split it.
##############################################################################

_local = threading.local()


@contextlib.contextmanager
def episode_tag(ep):
    previous = getattr(_local, 'tag', '')
    _local.tag = ep.tag
    try:
        yield
    finally:
        _local.tag = previous


def _tagged(message):
    tag = getattr(_local, 'tag', '')
    return f"{tag} {message}" if tag and message else message


def _emit(levelname, message, stream):
    info = {
        'levelname': levelname,
        'asctime': time.strftime(DEFAULT_TIME_FORMAT, time.localtime()),
        'message': _tagged(message),
    }
    stream.write(LOGGING_FORMAT % info + '\n')
    stream.flush()


def write_out(message):
    _emit('OUTPUT', message, sys.stdout)


def write_status(message):
    """Status message to stderr (progress updates independent of logging)"""
    _emit('STATUS', message, sys.stderr)


def log_warning(msg):
    logging.warning(_tagged(msg))


def log_error(msg):
    logging.error(_tagged(msg))


def log_info(msg):
    logging.info(_tagged(msg))


def log_debug(msg):
    logging.debug(_tagged(msg))


if __name__ == '__main__':
    sys.stdout = os.fdopen(sys.stdout.fileno(), 'w', 1)  # reopen STDOUT unbuffered
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(1)
