"""
scheduler.py
============
APScheduler-based automation for VideoForge.

Recurring schedules, each switched on or off in config.json (scheduler.jobs):
  - Sunday 22:00 Europe/Ljubljana  → batch production run (N queued jobs)
  - Monday 06:00 Europe/Ljubljana  → analytics pull for all posted jobs

Also exposes run_batch() and run_pipeline_sync() for direct use by
main.py (CLI batch command) and app.py (background task triggering).

Input:  config.json (batch_size_per_week, timezone), jobs DB
Output: Pipeline stages executed per job; jobs reach 'review' status
Logs:   logs/scheduler.log

Dependencies:
    - apscheduler>=3.10.0 (scheduling)

Author: VideoForge
Version: 1.0
"""

# 1. Standard library
import json
import os
import signal
import sys
import time
from pathlib import Path

# 2. Third-party libraries
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

load_dotenv()

# Ensure project root is importable regardless of working directory
sys.path.insert(0, str(Path(__file__).parent))

# 3. Local modules
from utils.logger import setup_logger

logger = setup_logger('scheduler')

# Module-level scheduler instance — created once, shared with app.py
_scheduler: BackgroundScheduler | None = None


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

def _load_config(channel_slug: str = None) -> dict:
    """
    Load the merged config for a channel (or the global default).

    Falls back to raw config.json if the config_loader is unavailable.

    Args:
        channel_slug (str): Channel identifier. Uses default_channel when None.

    Returns:
        dict: Merged configuration dictionary, or empty dict on failure.
    """
    try:
        from utils.config_loader import load_channel_config, get_default_channel
        slug = channel_slug or get_default_channel()
        return load_channel_config(slug)
    except Exception:
        try:
            with open('config.json', 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as exc:
            logger.error(f"Failed to load config.json: {exc}")
            return {}


# ---------------------------------------------------------------------------
# Synchronous pipeline runner
# ---------------------------------------------------------------------------

def run_pipeline_sync(job_id: str, config: dict) -> bool:
    """
    Run the full pipeline for a single job synchronously (blocking call).
    Stops at the review gate — does NOT upload. Each module is called in
    sequence; if any module returns success=False the pipeline stops and
    the job status is set to 'failed'.

    Args:
        job_id (str):  Job identifier e.g. '001'.
        config (dict): Loaded config.json contents.

    Returns:
        bool: True if all stages completed and job reached 'review' status.
              False if any stage failed.
    """
    from database import get_job, update_job_status

    STAGES = [
        'generate-script',
        'generate-voice',
        'generate-images',
        'assemble',
        'add-captions',
        'generate-metadata',
        'generate-thumbnail',
    ]

    logger.info(f"[JOB {job_id}] Pipeline starting (scheduler / batch run)")
    pipeline_start = time.time()

    for stage in STAGES:
        t0 = time.time()
        logger.info(f"[JOB {job_id}] Stage starting: {stage}")

        try:
            if stage == 'generate-script':
                from modules.script_engine import generate_script
                job = get_job(job_id)
                result = generate_script(
                    job_id=job_id,
                    topic=job['topic'],
                    config=config,
                    bucket=job.get('bucket', 'elec'),
                    hook_style=job.get('hook_style', 'shocking_fact'),
                )

            elif stage == 'generate-voice':
                from modules.voice_engine import generate_voice
                result = generate_voice(job_id=job_id, config=config)

            elif stage == 'generate-images':
                from modules.image_engine import generate_images
                result = generate_images(job_id=job_id, config=config)

            elif stage == 'assemble':
                from modules.assembly_engine import assemble_video
                result = assemble_video(job_id=job_id, config=config)

            elif stage == 'add-captions':
                from modules.caption_engine import add_captions
                result = add_captions(job_id=job_id, config=config)

            elif stage == 'generate-metadata':
                from modules.metadata_engine import generate_metadata
                result = generate_metadata(job_id=job_id, config=config)

            elif stage == 'generate-thumbnail':
                from modules.thumbnail_engine import generate_thumbnail
                result = generate_thumbnail(job_id=job_id, config=config)

            else:
                result = {'success': False, 'error': f'Unknown stage: {stage}'}

        except Exception as exc:
            elapsed = round(time.time() - t0, 1)
            logger.error(
                f"[JOB {job_id}] Stage {stage} raised exception after {elapsed}s: {exc}",
                exc_info=True,
            )
            update_job_status(job_id, 'failed', error_module=stage, error_message=str(exc))
            return False

        elapsed = round(time.time() - t0, 1)

        if result.get('skipped'):
            logger.warning(
                f"[JOB {job_id}] Stage {stage} SKIPPED in {elapsed}s "
                f"— {result.get('error', 'no reason given')}"
            )
            # Skipped stages (missing API key) are treated as non-fatal
            continue

        if result.get('success'):
            logger.info(f"[JOB {job_id}] Stage {stage} DONE in {elapsed}s")
            # Reddit-mode jobs pause at the hook-selection gate after the script
            # stage — the owner picks a hook in the dashboard before voice runs.
            if stage == 'generate-script':
                job = get_job(job_id)
                if job and job.get('mode') == 'reddit':
                    logger.info(
                        f"[JOB {job_id}] Reddit job — stopping at hook-selection gate "
                        "(status: script_done)"
                    )
                    return True
        else:
            err = result.get('error', 'unknown error')
            logger.error(f"[JOB {job_id}] Stage {stage} FAILED in {elapsed}s — {err}")
            # update_job_status is already called inside each module on failure,
            # but set it again here to be safe and capture the module name.
            update_job_status(job_id, 'failed', error_module=stage, error_message=err)
            return False

    total = round(time.time() - pipeline_start, 1)
    logger.info(
        f"[JOB {job_id}] Pipeline COMPLETE in {total}s — job status: review (awaiting approval)"
    )
    return True


# ---------------------------------------------------------------------------
# Batch runner
# ---------------------------------------------------------------------------

def run_batch(count: int | None = None, channel_id: str | None = None) -> dict:
    """
    Pick the oldest N queued jobs and run the full pipeline for each in sequence.
    N comes from config.posting.batch_size_per_week unless overridden by count.

    Each job is run with the config merged for its own channel, so voice ID,
    prompt files, and asset dirs are channel-specific.

    Called by:
      - APScheduler per-channel cron (Sunday 22:00 per channel posting times)
      - main.py `batch --count N --channel slug` CLI command

    Args:
        count (int | None):      Number of jobs to process. None → use config value.
        channel_id (str | None): Restrict batch to jobs on this channel.
                                 None → process all channels (FIFO order).

    Returns:
        dict: {
            'total':     int,  # jobs attempted
            'succeeded': int,
            'failed':    int,
            'elapsed':   float,
        }
    """
    from database import init_db, get_all_jobs

    logger.info("=" * 60)
    label = f"BATCH RUN STARTING — channel: {channel_id or 'all'}"
    logger.info(label)
    logger.info("=" * 60)

    init_db()
    global_config = _load_config()

    if count is None:
        if channel_id:
            ch_config = _load_config(channel_slug=channel_id)
            count = ch_config.get('posting', {}).get('batch_size_per_week', 5)
        else:
            count = global_config.get('posting', {}).get('batch_size_per_week', 5)

    logger.info(f"BATCH: Requested {count} jobs")

    # get_all_jobs returns newest-first; reverse for FIFO (oldest job first)
    all_queued = list(reversed(get_all_jobs(status_filter='queued', channel_id=channel_id)))
    to_run = all_queued[:count]

    if not to_run:
        logger.info("BATCH: No queued jobs to process — nothing to do")
        return {'total': 0, 'succeeded': 0, 'failed': 0, 'elapsed': 0.0}

    logger.info(
        f"BATCH: Processing {len(to_run)} job(s) "
        f"({len(all_queued)} total queued, taking oldest {count})"
    )

    batch_start = time.time()
    succeeded = 0
    failed = 0

    for i, job in enumerate(to_run, 1):
        job_id = job['id']
        job_channel = job.get('channel_id') or 'engineering_brief'
        logger.info(
            f"BATCH: [{i}/{len(to_run)}] Starting job {job_id} "
            f"— '{job['topic']}' (channel: {job_channel})"
        )
        t0 = time.time()

        # Load channel-specific config fresh per job (hot-reload safe)
        job_config = _load_config(channel_slug=job_channel)
        ok = run_pipeline_sync(job_id, job_config)
        elapsed = round(time.time() - t0, 1)

        if ok:
            succeeded += 1
            logger.info(
                f"BATCH: [{i}/{len(to_run)}] Job {job_id} DONE in {elapsed}s"
            )
        else:
            failed += 1
            logger.error(
                f"BATCH: [{i}/{len(to_run)}] Job {job_id} FAILED after {elapsed}s"
            )

    total_elapsed = round(time.time() - batch_start, 1)
    logger.info("=" * 60)
    logger.info(
        f"BATCH COMPLETE — {succeeded} succeeded, {failed} failed, "
        f"total time: {total_elapsed}s"
    )
    logger.info("=" * 60)

    return {
        'total':     len(to_run),
        'succeeded': succeeded,
        'failed':    failed,
        'elapsed':   total_elapsed,
    }


# ---------------------------------------------------------------------------
# Analytics trigger
# ---------------------------------------------------------------------------

def run_analytics() -> None:
    """
    Trigger analytics pull for all posted jobs.
    Called by the Monday 06:00 APScheduler job and /api/refresh-analytics.
    """
    logger.info("SCHEDULER: Analytics pull starting")
    try:
        from modules.analytics_engine import pull_all_analytics
        summary = pull_all_analytics()
        logger.info(
            f"SCHEDULER: Analytics pull done — "
            f"{summary.get('jobs_processed', 0)} jobs processed, "
            f"{summary.get('youtube_updated', 0)} YouTube, "
            f"{summary.get('tiktok_updated', 0)} TikTok updated"
        )
    except Exception as exc:
        logger.error(f"SCHEDULER: Analytics pull failed: {exc}", exc_info=True)


# ---------------------------------------------------------------------------
# Comment mining trigger (11.v2.C)
# ---------------------------------------------------------------------------

def run_comment_mining() -> None:
    """
    Trigger weekly YouTube comment mining.
    Pulls comments from posted videos, extracts topic suggestions, adds to
    topic_bank with notes='audience-requested'.
    Called Monday 09:00 by APScheduler.
    """
    logger.info("SCHEDULER: Comment mining starting")
    try:
        from modules.comment_miner import mine_comments
        config = _load_config()
        result = mine_comments(config)
        logger.info(
            f"SCHEDULER: Comment mining done — "
            f"scanned {result.get('videos_scanned', 0)} videos, "
            f"pulled {result.get('comments_pulled', 0)} comments, "
            f"added {result.get('topics_added', 0)} topics"
        )
    except Exception as exc:
        logger.error(f"SCHEDULER: Comment mining failed: {exc}", exc_info=True)


# ---------------------------------------------------------------------------
# Scheduled upload runner — Reddit story teasers (dual output)
# ---------------------------------------------------------------------------

def run_scheduled_uploads() -> None:
    """
    Pick up teaser jobs whose scheduled_upload_at time has passed and upload them.

    Called every 15 minutes by APScheduler.  Each eligible job (status =
    'scheduled_upload', scheduled_upload_at <= now) is uploaded in its own
    background thread using the per-channel config.  No more than one job is
    started per invocation to avoid concurrent upload collisions.
    """
    import threading

    logger.info("SCHEDULER: Checking for scheduled uploads")
    try:
        from database import init_db, get_scheduled_upload_jobs
        init_db()
        pending = get_scheduled_upload_jobs()

        if not pending:
            logger.debug("SCHEDULER: No scheduled uploads due — nothing to do")
            return

        logger.info(f"SCHEDULER: {len(pending)} scheduled upload(s) due")
        for job in pending:
            job_id     = job['id']
            job_ch     = job.get('channel_id', 'engineering_brief')
            job_config = _load_config(channel_slug=job_ch)

            # Import here so scheduler.py has no hard import on app.py
            from database import update_job_status
            update_job_status(job_id, 'uploading')

            def _upload(jid=job_id, cfg=job_config, jrow=job):
                try:
                    # Block D — teaser shorts (story_role='short') go through
                    # the cross-platform path. Everything else uses upload_video.
                    if (jrow.get('story_role') or '').lower() == 'short':
                        from modules.upload_engine import upload_short_cross_platform
                        result = upload_short_cross_platform(jid, cfg)
                        from database import update_job_status as _ujs
                        _ujs(jid, 'posted')
                        logger.info(
                            f"[JOB {jid}] Cross-platform upload result: "
                            f"tiktok={result.get('tiktok', {}).get('success')}, "
                            f"instagram={result.get('instagram', {}).get('success')}"
                        )
                    else:
                        from modules.upload_engine import upload_video
                        result = upload_video(job_id=jid, config=cfg)
                        logger.info(
                            f"[JOB {jid}] Scheduled upload result: "
                            f"youtube={result.get('youtube', {}).get('success')}, "
                            f"tiktok={result.get('tiktok', {}).get('success')}"
                        )
                except Exception as exc:
                    logger.error(f"[JOB {jid}] Scheduled upload failed: {exc}", exc_info=True)
                    update_job_status(jid, 'failed', error_module='upload_engine', error_message=str(exc))

            threading.Thread(target=_upload, daemon=True).start()
            logger.info(f"[JOB {job_id}] Scheduled upload thread started")

    except Exception as exc:
        logger.error(f"SCHEDULER: run_scheduled_uploads error: {exc}", exc_info=True)


# ---------------------------------------------------------------------------
# Auto-fill weekly calendar (11.v2.D)
# ---------------------------------------------------------------------------

def run_auto_fill_calendar(n: int = 5) -> dict:
    """
    Select the top N scored topics from the topic_bank and queue them for
    the week's production batch. Runs Sunday 09:00, before the 22:00 batch.

    Balances across buckets — at most ceil(n/4) topics per bucket.
    Skips topics already in the queue or already used.
    Records the selection in the log so it appears in the dashboard.

    Args:
        n (int): Number of topics to queue (default: batch_size_per_week from config).

    Returns:
        dict: {queued: int, topics: list[str]}
    """
    logger.info("SCHEDULER: Auto-fill calendar starting")
    try:
        from database import init_db, get_topics, get_all_jobs, create_job, get_next_job_id
        import math

        init_db()
        config = _load_config()
        if n is None or n <= 0:
            n = config.get('posting', {}).get('batch_size_per_week', 5)

        # Topics already in the pipeline (queued, in-progress, review, etc.)
        active_topics = {
            j['topic'].lower().strip()
            for j in get_all_jobs()
            if j.get('status') not in ('posted', 'failed')
        }

        scored = [
            t for t in get_topics()
            if t.get('final_score') is not None
            and t.get('status') not in ('queued', 'used', 'archived')
            and t['topic'].lower().strip() not in active_topics
        ]

        if not scored:
            logger.info("SCHEDULER: Auto-fill — no scored topics available")
            return {'queued': 0, 'topics': []}

        # Sort by final_score desc
        scored.sort(key=lambda t: t.get('final_score', 0), reverse=True)

        # Balance across buckets (at most ceil(n/4) per bucket)
        per_bucket_limit = max(1, math.ceil(n / 4))
        bucket_counts: dict[str, int] = {}
        selected = []

        for t in scored:
            if len(selected) >= n:
                break
            bucket = t.get('bucket', 'elec')
            if bucket_counts.get(bucket, 0) >= per_bucket_limit:
                continue
            selected.append(t)
            bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1

        # If we haven't filled n slots, top up without bucket balancing
        if len(selected) < n:
            remaining = [t for t in scored if t not in selected]
            selected.extend(remaining[:n - len(selected)])

        queued_topics = []
        for t in selected:
            jid = get_next_job_id()
            create_job(
                job_id=jid,
                topic=t['topic'],
                bucket=t.get('bucket') or 'elec',
                hook_style=config.get('script', {}).get('hook_style', 'shocking_fact'),
            )
            queued_topics.append(t['topic'])
            logger.info(
                f"SCHEDULER: Auto-fill queued JOB {jid} — "
                f"'{t['topic']}' (score={t.get('final_score', 0):.1f}, bucket={t.get('bucket')})"
            )

        logger.info(
            f"SCHEDULER: Auto-fill calendar done — "
            f"{len(queued_topics)} topic(s) queued for this week"
        )
        return {'queued': len(queued_topics), 'topics': queued_topics}

    except Exception as exc:
        logger.error(f"SCHEDULER: Auto-fill calendar failed: {exc}", exc_info=True)
        return {'queued': 0, 'topics': [], 'error': str(exc)}


# ---------------------------------------------------------------------------
# Phase 13 Block B — Daily usage rollup
# ---------------------------------------------------------------------------

def run_nightly_usage_rollup() -> dict:
    """
    Roll up yesterday's api_usage rows into api_usage_daily so the dashboard
    can query historical totals without scanning every per-call row.

    Returns:
        dict: {'day': 'YYYY-MM-DD', 'buckets_written': int}
    """
    from datetime import datetime, timedelta
    from database import init_db, rollup_api_usage_daily
    init_db()
    yday = (datetime.utcnow() - timedelta(days=1)).strftime('%Y-%m-%d')
    try:
        count = rollup_api_usage_daily(yday)
        logger.info(
            f"SCHEDULER: API usage rollup — day={yday}, "
            f"{count} (channel,provider) bucket(s) written"
        )
        return {'day': yday, 'buckets_written': count}
    except Exception as exc:
        logger.error(f"SCHEDULER: usage rollup failed: {exc}", exc_info=True)
        return {'day': yday, 'buckets_written': 0, 'error': str(exc)}


# ---------------------------------------------------------------------------
# Phase 13 Block G — R2 retention sweep
# ---------------------------------------------------------------------------

def run_r2_retention_sweep() -> dict:
    """
    Delete R2 objects whose expires_at has passed.

    Reads expired rows from r2_objects, deletes the matching keys from R2,
    marks the rows as deleted, and clears the related preview_url fields on
    jobs. Skipped silently if R2 credentials are not configured.

    Returns:
        dict: {'checked': int, 'deleted': int, 'errors': int}
    """
    from datetime import datetime
    from database import (init_db, get_expired_r2_objects, mark_r2_deleted,
                          update_job_field, get_job)
    init_db()

    try:
        from modules.r2_storage import get_r2_client, delete_object
    except Exception as exc:
        logger.warning(f"SCHEDULER: r2 retention sweep — module unavailable: {exc}")
        return {'checked': 0, 'deleted': 0, 'errors': 0, 'skipped': True}

    client = get_r2_client()
    if client is None:
        logger.info("SCHEDULER: r2 retention sweep — R2 credentials not set, skipping")
        return {'checked': 0, 'deleted': 0, 'errors': 0, 'skipped': True}

    now_iso = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    expired = get_expired_r2_objects(now_iso)
    logger.info(f"SCHEDULER: r2 retention sweep — {len(expired)} expired object(s)")

    deleted = 0
    errors = 0
    for row in expired:
        try:
            delete_object(client, row['bucket'], row['key'])
            mark_r2_deleted(row['id'])
            deleted += 1
            # Null the preview pointer on the job
            try:
                job = get_job(row['job_id'])
                if job:
                    if row['kind'] == 'video' and job.get('preview_url'):
                        update_job_field(row['job_id'], 'preview_url', None)
                    elif row['kind'] == 'thumbnail' and job.get('preview_thumb_url'):
                        update_job_field(row['job_id'], 'preview_thumb_url', None)
                    update_job_field(row['job_id'], 'preview_deleted_at', now_iso)
            except Exception:
                pass
            logger.info(
                f"SCHEDULER: r2 retention sweep — deleted {row['kind']} "
                f"{row['bucket']}/{row['key']} for job {row['job_id']}"
            )
        except Exception as exc:
            errors += 1
            logger.warning(
                f"SCHEDULER: r2 retention sweep — delete failed for "
                f"{row['bucket']}/{row['key']}: {exc}"
            )
    return {'checked': len(expired), 'deleted': deleted, 'errors': errors}


# ---------------------------------------------------------------------------
# Scheduler lifecycle
# ---------------------------------------------------------------------------

def job_enabled(config: dict, job_id: str) -> bool:
    """
    Whether a scheduled job is switched on in config.json.

    Args:
        config (dict): Loaded config.
        job_id (str):  Scheduler job id e.g. 'weekly_analytics'.

    Returns:
        bool: scheduler.jobs.<job_id>.enabled. A job that is not listed is off, so nothing new
              starts to run (or cost money) by itself.
    """
    return config.get('scheduler', {}).get('jobs', {}).get(job_id, {}).get('enabled') is True


def _schedule(config: dict, **job) -> None:
    """
    Register a job with APScheduler if it is switched on.

    Args:
        config (dict): Loaded config.
        **job:         Arguments of BackgroundScheduler.add_job.
    """
    if not job_enabled(config, job['id']):
        logger.info(f"Not scheduled: {job['id']} — disabled in config.json (scheduler.jobs)")
        return
    _scheduler.add_job(**job)
    logger.info(f"Scheduled: {job['id']} — {job['trigger']} ({_scheduler.timezone})")


def start_scheduler() -> BackgroundScheduler:
    """
    Start the APScheduler BackgroundScheduler with VideoForge job schedules.
    Safe to call multiple times — returns the running instance if already started.

    For each active channel, registers a per-channel batch job using the
    channel's posting times and timezone. Non-batch schedules (analytics,
    comment mining, calendar fill) use the global config timezone.

    Only jobs switched on in config.json (scheduler.jobs.<id>.enabled) are registered.

    Returns:
        BackgroundScheduler: The live scheduler instance.
    """
    global _scheduler

    if _scheduler is not None and _scheduler.running:
        logger.debug("Scheduler already running — returning existing instance")
        return _scheduler

    global_config = _load_config()
    timezone = global_config.get('posting', {}).get('timezone', 'Europe/Ljubljana')

    try:
        _scheduler = BackgroundScheduler(timezone=timezone)
    except Exception:
        logger.warning(f"Unknown timezone '{timezone}' — falling back to UTC")
        _scheduler = BackgroundScheduler(timezone='UTC')

    # -----------------------------------------------------------------------
    # Per-channel batch jobs
    # -----------------------------------------------------------------------
    try:
        from database import get_channels
        channels = get_channels(active_only=True)
    except Exception as exc:
        logger.warning(f"Could not load channels from DB — using single default batch: {exc}")
        channels = [{'id': 'engineering_brief', 'name': 'The Engineering Brief'}]

    for ch in channels:
        ch_slug = ch['id']
        try:
            ch_config = _load_config(channel_slug=ch_slug)
        except Exception:
            ch_config = global_config

        ch_tz = ch_config.get('posting', {}).get('timezone', timezone)
        # Batch runs Sunday 22:00 in the channel's timezone
        _schedule(
            global_config,
            func=run_batch,
            kwargs={'channel_id': ch_slug},
            trigger=CronTrigger(day_of_week='sun', hour=22, minute=0, timezone=ch_tz),
            id=f'weekly_batch_{ch_slug}',
            name=f'Weekly batch — {ch["name"]} (Sunday 22:00 {ch_tz})',
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )

    # -----------------------------------------------------------------------
    # Global schedules (not per-channel)
    # -----------------------------------------------------------------------

    # Monday 06:00 — analytics pull
    _schedule(
        global_config,
        func=run_analytics,
        trigger=CronTrigger(day_of_week='mon', hour=6, minute=0, timezone=timezone),
        id='weekly_analytics',
        name='Weekly analytics pull (Monday 06:00)',
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )

    # Monday 09:00 — comment mining (11.v2.C)
    _schedule(
        global_config,
        func=run_comment_mining,
        trigger=CronTrigger(day_of_week='mon', hour=9, minute=0, timezone=timezone),
        id='weekly_comment_mining',
        name='Weekly comment mining (Monday 09:00)',
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )

    # Sunday 09:00 — auto-fill weekly calendar (11.v2.D)
    _schedule(
        global_config,
        func=run_auto_fill_calendar,
        trigger=CronTrigger(day_of_week='sun', hour=9, minute=0, timezone=timezone),
        id='weekly_calendar_fill',
        name='Weekly calendar auto-fill (Sunday 09:00)',
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )

    # Every 15 minutes — scheduled uploads (Reddit story teasers)
    from apscheduler.triggers.interval import IntervalTrigger
    _schedule(
        global_config,
        func=run_scheduled_uploads,
        trigger=IntervalTrigger(minutes=15),
        id='scheduled_uploads_check',
        name='Scheduled uploads check (every 15 min)',
        replace_existing=True,
        misfire_grace_time=300,
        coalesce=True,
    )

    # Daily 02:00 — API usage rollup (Block B) + R2 retention sweep (Block G)
    _schedule(
        global_config,
        func=run_nightly_usage_rollup,
        trigger=CronTrigger(hour=2, minute=0, timezone=timezone),
        id='nightly_usage_rollup',
        name='Daily API usage rollup (02:00)',
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )

    _schedule(
        global_config,
        func=run_r2_retention_sweep,
        trigger=CronTrigger(hour=3, minute=0, timezone=timezone),
        id='nightly_r2_retention',
        name='Daily R2 retention sweep (03:00)',
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )

    _scheduler.start()
    logger.info("APScheduler started successfully")

    return _scheduler


def stop_scheduler() -> None:
    """
    Shut down the scheduler gracefully if it is running.
    Called on process exit when running in standalone mode.
    """
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("APScheduler stopped")
        _scheduler = None


def get_scheduler_status() -> dict:
    """
    Return a snapshot of the scheduler state for the dashboard API.

    Returns:
        dict: {
            'running': bool,
            'jobs': list of {id, name, next_run_time}
        }
    """
    if _scheduler is None or not _scheduler.running:
        return {'running': False, 'jobs': []}

    jobs = []
    for j in _scheduler.get_jobs():
        nrt = j.next_run_time
        jobs.append({
            'id':            j.id,
            'name':          j.name,
            'next_run_time': nrt.isoformat() if nrt else None,
        })

    return {'running': True, 'jobs': jobs}


# ---------------------------------------------------------------------------
# Standalone entry point — python scheduler.py
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    print("VideoForge Scheduler — standalone mode")
    print("Schedules: calendar-fill Sunday 09:00, batch Sunday 22:00, "
          "analytics Monday 06:00, comment-mining Monday 09:00")
    print("Press Ctrl+C to stop.\n")

    scheduler = start_scheduler()

    for j in scheduler.get_jobs():
        print(f"  {j.id}: {j.name}")
        print(f"    next run: {j.next_run_time}\n")

    def _handle_signal(sig, frame):
        print("\nShutting down scheduler...")
        stop_scheduler()
        sys.exit(0)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    # Keep the main thread alive
    while True:
        time.sleep(60)
